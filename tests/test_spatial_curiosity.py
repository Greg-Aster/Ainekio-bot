from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import math
import unittest

from gateway.environment_adapter import EnvironmentAdapter, EnvironmentAdapterConfig
from gateway.plugins import CameraAnalysis
from gateway.perception import RecognitionResult, RecognizedObject
from gateway.spatial_curiosity import (
    CAMERA_HFOV_DEG,
    IMPLAUSIBLE_COMPANION_AFFORDANCE_LABELS,
    SpatialCuriosityTracker,
    normalize_heading_deg,
    sector_for_heading,
    sectors_within_camera_hfov,
)


def _yaw_quaternion(yaw_deg: float) -> list[float]:
    half = math.radians(yaw_deg) * 0.5
    return [math.cos(half), 0.0, 0.0, math.sin(half)]


class SpatialCuriosityUnitTests(unittest.TestCase):
    def test_sector_binning_wraps_across_360(self) -> None:
        self.assertEqual(sector_for_heading(0.0), 0)
        self.assertEqual(sector_for_heading(22.4), 0)
        self.assertEqual(sector_for_heading(-22.4), 0)
        self.assertEqual(sector_for_heading(22.6), 1)
        self.assertEqual(sector_for_heading(90.0), 2)
        self.assertEqual(sector_for_heading(180.0), 4)
        self.assertEqual(sector_for_heading(-45.0), 7)
        self.assertEqual(normalize_heading_deg(-15.0), 345.0)
        self.assertEqual(normalize_heading_deg(359.99), 0.0)

    def test_stationary_person_does_not_reset_human_inactivity_repeatedly(self) -> None:
        tracker = SpatialCuriosityTracker()
        robot = {"epoch": 1, "active_walk": None}
        yaw = {"available": True, "degrees": 0.0}

        tracker.snapshot("r1", robot, now=100.0, yaw_measurement=yaw)
        # Person enters view at t=100 -> resets human activity
        tracker.record_camera_observation(
            "r1",
            1,
            100.0,
            recognition={
                "objects": [
                    {
                        "label": "person",
                        "box": {"x": 0.4, "y": 0.2, "width": 0.2, "height": 0.5},
                        "identity": {"state": "face_match", "personId": "greg", "name": "Greg", "faceAgeMs": 0, "similarity": 0.9},
                    }
                ]
            },
        )
        snap1 = tracker.snapshot("r1", robot, now=100.0, yaw_measurement=yaw)
        assert snap1 is not None
        self.assertEqual(snap1["secondsSinceHumanActivity"], 0.0)

        # Same person still sitting quietly at t=750 (650s later) -> must NOT reset to 0!
        tracker.record_camera_observation(
            "r1",
            1,
            750.0,
            recognition={
                "objects": [
                    {
                        "label": "person",
                        "box": {"x": 0.41, "y": 0.2, "width": 0.2, "height": 0.5},
                        "identity": {"state": "tracked", "personId": "greg", "name": "Greg", "faceAgeMs": 500},
                    }
                ]
            },
        )
        snap2 = tracker.snapshot("r1", robot, now=750.0, yaw_measurement=yaw)
        assert snap2 is not None
        self.assertEqual(snap2["secondsSinceHumanActivity"], 650.0)

        # Voice utterance at t=760 -> resets to 0
        tracker.record_human_activity("r1", 760.0)
        snap3 = tracker.snapshot("r1", robot, now=765.0, yaw_measurement=yaw)
        assert snap3 is not None
        self.assertEqual(snap3["secondsSinceHumanActivity"], 5.0)

    def test_object_sector_projection_inspection_and_pickup_reset(self) -> None:
        tracker = SpatialCuriosityTracker()
        robot = {"epoch": 3, "active_walk": None}
        yaw = {"available": True, "degrees": 90.0}
        locomotion = {"position": {"available": True, "freeFloorMeters": 1.45}}

        tracker.snapshot("r1", robot, now=10.0, yaw_measurement=yaw, locomotion_measurement=locomotion)
        tracker.record_camera_observation(
            "r1",
            3,
            10.0,
            recognition={
                "objects": [
                    {"label": "backpack", "trackId": "obj-4", "box": {"x": 0.45, "y": 0.3, "width": 0.1, "height": 0.1}}
                ]
            },
            close_capture=False,
        )
        snap = tracker.snapshot("r1", robot, now=22.0, yaw_measurement=yaw, locomotion_measurement=locomotion)
        assert snap is not None
        self.assertEqual(snap["currentSector"], 2)
        self.assertEqual(snap["sectors"][2]["freeFloorMeters"], 1.45)
        self.assertEqual(snap["sectors"][2]["lastSeenSecAgo"], 12.0)
        self.assertIsNone(snap["sectors"][0]["lastSeenSecAgo"])
        self.assertEqual(len(snap["trackedObjects"]), 1)
        self.assertFalse(snap["trackedObjects"][0]["inspected"])

        # Explicit markInspected marks obj-4 inspected
        marked = tracker.mark_inspected("r1", ["obj-4"])
        self.assertEqual(marked, ["obj-4"])
        snap_inspected = tracker.snapshot("r1", robot, now=23.0, yaw_measurement=yaw)
        assert snap_inspected is not None
        self.assertTrue(snap_inspected["trackedObjects"][0]["inspected"])

        # Pickup / tipped reset clears sectors and trackedObjects while preserving human activity recency
        tracker.record_human_activity("r1", 20.0)
        tracker.reset_placement("r1", 3, 25.0)
        snap_reset = tracker.snapshot("r1", robot, now=30.0, yaw_measurement=yaw)
        assert snap_reset is not None
        self.assertEqual(snap_reset["trackedObjects"], [])
        self.assertIsNone(snap_reset["sectors"][2]["lastSeenSecAgo"])
        self.assertEqual(snap_reset["secondsSinceHumanActivity"], 10.0)

    def test_depth_spatial_floor_clearance_and_vanished_sector_track_pruning(self) -> None:
        tracker = SpatialCuriosityTracker()
        robot = {"epoch": 1, "active_walk": None}
        yaw = {"available": True, "degrees": 0.0}
        # Single-frame MoGe snapshot: position.available is False (no 2-frame VIO yet),
        # but depthSpatial 8x8 grid is available with 1.85m corridor/floor depth.
        locomotion = {
            "position": {
                "available": False,
                "reason": "Camera frame has no capture-aligned IMU attitude",
                "depthSpatial": {
                    "schema": "ainekio-depth-grid-v1",
                    "available": True,
                    "rows": 8,
                    "columns": 8,
                    "values": [1.85] * 64,
                    "valid": [True] * 64,
                },
            }
        }
        tracker.snapshot("r1", robot, now=10.0, yaw_measurement=yaw, locomotion_measurement=locomotion)
        tracker.record_camera_observation(
            "r1",
            1,
            10.0,
            recognition={
                "objects": [
                    {"label": "banana", "trackId": "old-banana", "box": {"x": 0.45, "y": 0.4, "width": 0.1, "height": 0.1}},
                    {"label": "unknown_floortopology", "trackId": "bogus-1", "box": {"x": 0.1, "y": 0.5, "width": 0.8, "height": 0.3}},
                ]
            },
        )
        snap1 = tracker.snapshot("r1", robot, now=12.0, yaw_measurement=yaw, locomotion_measurement=locomotion)
        assert snap1 is not None
        self.assertEqual(snap1["sectors"][0]["freeFloorMeters"], 1.85)
        self.assertEqual(snap1["sectors"][0]["objects"], ["banana"])
        self.assertEqual([o["trackId"] for o in snap1["trackedObjects"]], ["old-banana"])

        # Re-observing sector 0 later when old-banana is gone prunes vanished sector-0 tracks
        tracker.record_camera_observation(
            "r1",
            1,
            40.0,
            recognition={
                "objects": [
                    {"label": "bench", "trackId": "new-bench", "box": {"x": 0.45, "y": 0.4, "width": 0.2, "height": 0.2}},
                ]
            },
        )
        snap2 = tracker.snapshot("r1", robot, now=41.0, yaw_measurement=yaw)
        assert snap2 is not None
        self.assertEqual(snap2["sectors"][0]["objects"], ["bench"])
        self.assertEqual([o["trackId"] for o in snap2["trackedObjects"]], ["new-bench"])

    def test_camera_hfov_sector_coverage_boundary_headings_and_empty_frames(self) -> None:
        self.assertEqual(CAMERA_HFOV_DEG, 62.0)
        # Exact sector centers: adjacent centers are 45 deg > 31 deg away -> only current sector
        self.assertEqual(sectors_within_camera_hfov(90.0), [2])
        self.assertEqual(sectors_within_camera_hfov(0.0), [0])
        # Boundary heading 110 deg: 20 deg from sector 2 (90 deg) and 25 deg from sector 3 (135 deg)
        self.assertEqual(sectors_within_camera_hfov(110.0), [2, 3])
        # Wrap-around boundary across 360/0: 345 deg is 15 deg from sector 0 (0 deg) and 30 deg from sector 7 (315 deg);
        # 348 deg is 33 deg > 31 deg from sector 7 (315 deg), so only sector 0 is within +/-31 deg.
        self.assertEqual(sectors_within_camera_hfov(345.0), [0, 7])
        self.assertEqual(sectors_within_camera_hfov(348.0), [0])

        tracker = SpatialCuriosityTracker()
        robot = {"epoch": 1, "active_walk": None}

        # Exact sector center 90 deg with empty objects marks ONLY sector 2
        tracker.snapshot("r-center", robot, now=10.0, yaw_measurement={"available": True, "degrees": 90.0})
        tracker.record_camera_observation("r-center", 1, 10.0, recognition={"objects": []})
        snap_center = tracker.snapshot("r-center", robot, now=12.0, yaw_measurement={"available": True, "degrees": 90.0})
        assert snap_center is not None
        seen_center = [s["sector"] for s in snap_center["sectors"] if s["lastSeenSecAgo"] is not None]
        self.assertEqual(seen_center, [2])

        # Off-center heading 110 deg with empty objects marks BOTH sector 2 and sector 3
        tracker.snapshot("r-110", robot, now=20.0, yaw_measurement={"available": True, "degrees": 110.0})
        tracker.record_camera_observation("r-110", 1, 20.0, recognition={"objects": []})
        snap_110 = tracker.snapshot("r-110", robot, now=25.0, yaw_measurement={"available": True, "degrees": 110.0})
        assert snap_110 is not None
        self.assertEqual(snap_110["currentSector"], 2)
        seen_110 = [s["sector"] for s in snap_110["sectors"] if s["lastSeenSecAgo"] is not None]
        self.assertEqual(seen_110, [2, 3])
        self.assertEqual(snap_110["sectors"][2]["lastSeenSecAgo"], 5.0)
        self.assertEqual(snap_110["sectors"][3]["lastSeenSecAgo"], 5.0)

        # Wrap-around heading 345 deg with recognition=None (no objects list) marks BOTH sector 0 and sector 7
        tracker.snapshot("r-wrap", robot, now=30.0, yaw_measurement={"available": True, "degrees": 345.0})
        tracker.record_camera_observation("r-wrap", 1, 30.0, recognition=None)
        snap_wrap = tracker.snapshot("r-wrap", robot, now=31.0, yaw_measurement={"available": True, "degrees": 345.0})
        assert snap_wrap is not None
        seen_wrap = [s["sector"] for s in snap_wrap["sectors"] if s["lastSeenSecAgo"] is not None]
        self.assertEqual(seen_wrap, [0, 7])

    def test_depth_spatial_near_quantile_detects_thin_legs_and_ignores_single_cell_noise(self) -> None:
        robot = {"epoch": 1, "active_walk": None}
        yaw = {"available": True, "degrees": 0.0}

        def make_locomotion(values: list[float], valid: list[bool], counter: int) -> dict[str, object]:
            return {
                "position": {
                    "available": False,
                    "frameCounter": counter,
                    "observedAt": f"2026-12-09T20:40:0{counter}Z",
                    "depthSpatial": {
                        "schema": "ainekio-depth-grid-v1",
                        "available": True,
                        "rows": 8,
                        "columns": 8,
                        "values": values,
                        "valid": valid,
                    },
                }
            }

        tracker = SpatialCuriosityTracker()

        # 1. Thin vertical chair/tripod leg occupies 4 of 16 center-foreground cells
        #    (rows [2, 3, 4, 5] x col 3) at 0.26m while 12 background cells see a wall at 3.20m.
        leg_vals = [3.20] * 64
        for row in (2, 3, 4, 5):
            leg_vals[row * 8 + 3] = 0.26
        snap_leg = tracker.snapshot("r-leg", robot, now=10.0, yaw_measurement=yaw, locomotion_measurement=make_locomotion(leg_vals, [True] * 64, 1))
        assert snap_leg is not None
        self.assertEqual(snap_leg["sectors"][0]["freeFloorMeters"], 0.26)
        self.assertEqual([b["sector"] for b in snap_leg["blockedSectors"]], [0])
        self.assertNotIn(0, [s["sector"] for s in snap_leg["openSectors"]])

        # 2. Partial validity: 12 valid cells in rows [2..5] x cols [2..5] with 3 thin crossbar cells at 0.29m
        #    (25% of 12 valid cells) still registers blocked.
        partial_vals = [2.80] * 64
        partial_valid = [True] * 64
        for col in (2, 3, 4, 5):
            partial_valid[2 * 8 + col] = False  # 4 invalid cells -> 12 valid cells left
        for col in (2, 3, 4):
            partial_vals[4 * 8 + col] = 0.29  # 3 close cells
        snap_partial = tracker.snapshot("r-partial", robot, now=15.0, yaw_measurement=yaw, locomotion_measurement=make_locomotion(partial_vals, partial_valid, 2))
        assert snap_partial is not None
        self.assertEqual(snap_partial["sectors"][0]["freeFloorMeters"], 0.29)
        self.assertEqual([b["sector"] for b in snap_partial["blockedSectors"]], [0])

        # 3. Single noisy outlier cell (1 of 16 cells at 0.15m) in an open 2.40m room must NOT false-block.
        noise_vals = [2.40] * 64
        noise_vals[3 * 8 + 4] = 0.15
        snap_noise = tracker.snapshot("r-noise", robot, now=20.0, yaw_measurement=yaw, locomotion_measurement=make_locomotion(noise_vals, [True] * 64, 3))
        assert snap_noise is not None
        self.assertEqual(snap_noise["sectors"][0]["freeFloorMeters"], 2.4)
        self.assertEqual(snap_noise["blockedSectors"], [])
        self.assertIn(0, [s["sector"] for s in snap_noise["openSectors"]])

        # 4. Fewer than 4 valid samples in the center-foreground window falls back to median.
        sparse_vals = [2.20] * 64
        sparse_valid = [False] * 64
        sparse_valid[2 * 8 + 2] = True
        sparse_vals[2 * 8 + 2] = 0.20
        sparse_valid[3 * 8 + 3] = True
        sparse_vals[3 * 8 + 3] = 1.80
        sparse_valid[4 * 8 + 4] = True
        sparse_vals[4 * 8 + 4] = 2.20
        snap_sparse = tracker.snapshot("r-sparse", robot, now=25.0, yaw_measurement=yaw, locomotion_measurement=make_locomotion(sparse_vals, sparse_valid, 4))
        assert snap_sparse is not None
        self.assertEqual(snap_sparse["sectors"][0]["freeFloorMeters"], 1.8)
        self.assertEqual(snap_sparse["blockedSectors"], [])

    def test_record_obstruction_with_explicit_heading_marks_target_sector(self) -> None:
        tracker = SpatialCuriosityTracker()
        robot = {"epoch": 1, "active_walk": None}
        # Facing sector 0 (0 deg), explicitly mark heading 135 deg (sector 3) obstructed.
        tracker.snapshot("r1", robot, now=10.0, yaw_measurement={"available": True, "degrees": 0.0})
        marked_sector = tracker.record_obstruction("r1", 1, now=12.0, heading_deg=135.0, max_free_floor_meters=0.20)
        self.assertEqual(marked_sector, 3)
        snap = tracker.snapshot("r1", robot, now=13.0, yaw_measurement={"available": True, "degrees": 0.0})
        assert snap is not None
        self.assertEqual(snap["blockedSectors"], [{"sector": 3, "centerDeg": 135, "freeFloorMeters": 0.2}])
        self.assertIn(0, [s["sector"] for s in snap["openSectors"]])
        self.assertNotIn(3, [s["sector"] for s in snap["openSectors"]])


class AdapterSpatialCuriosityIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_environment_adapter_observation_emits_spatial_curiosity_and_resets_on_tipped(self) -> None:
        now_mono = 50.0
        now_utc = datetime(2026, 11, 13, 22, 0, 0, tzinfo=timezone.utc)

        class StubGateway:
            instance_id = "gw-curiosity"

            def __init__(self) -> None:
                self.events = []

            def clock(self) -> float:
                return now_mono

            def subscribe_events(self, cb):
                self.events.append(cb)

            def subscribe_external_speech(self, cb):
                pass

            def subscribe_frames(self, cb):
                pass

            def subscribe_transcripts(self, cb):
                pass

            def status(self):
                return {
                    "robots": {
                        "ainekio-p4": {
                            "connected": True,
                            "connection_state": "online",
                            "epoch": 2,
                            "model": "v2-12servo",
                            "features": ["locomotion_v1", "command_deadline_v1"],
                            "capabilities": {"speaker": True, "microphone": True},
                            "active_walk": None,
                            "status": {
                                "camera_ready": True,
                                "imu": {
                                    "available": True,
                                    "fresh": True,
                                    "frame": "body_nominal",
                                    "orientation_wxyz": _yaw_quaternion(45.0),
                                    "received_at": now_utc.isoformat(),
                                    "timestamp_us": 1000,
                                    "boot_id": "b1",
                                },
                            },
                        }
                    }
                }

        gw = StubGateway()
        adapter = EnvironmentAdapter(
            gw,  # type: ignore[arg-type]
            EnvironmentAdapterConfig(
                token="secret-token",
                session_id="ainekio-01",
                receipt_path=":memory:",
            ),
            clock=lambda: now_mono,
            utcnow=lambda: now_utc,
        )
        adapter._bridge_ready = True

        analysis = CameraAnalysis(
            robot_id="ainekio-p4",
            epoch=2,
            counter=10,
            received_at=now_mono,
            completed_at=now_mono,
            jpeg=b"\xff\xd8\xff\xd9",
            result=RecognitionResult(
                backend="yoloe",
                model="yoloe-v8",
                summary="mug on floor",
                objects=(RecognizedObject(label="mug", score=0.9, box=(0.4, 0.4, 0.2, 0.2), track_id="t-mug"),),
                uncertainties=(),
            ),
        )
        await adapter.publish_camera_analysis(analysis, max_frame_age_s=5.0)
        now_mono = 54.0

        obs = adapter._observation()
        sc = obs["state"]["spatialCuriosity"]
        self.assertEqual(sc["headingDeg"], 45.0)
        self.assertEqual(sc["currentSector"], 1)
        self.assertEqual(sc["sectors"][1]["lastSeenSecAgo"], 4.0)
        self.assertEqual(sc["sectors"][1]["objects"], ["mug"])
        self.assertEqual(sc["trackedObjects"][0]["trackId"], "t-mug")
        self.assertFalse(sc["trackedObjects"][0]["inspected"])

        # Mark inspected through _read_camera_visual
        sent: list[dict[str, object]] = []

        async def capture_send(payload, *, websocket=None):
            sent.append(payload)
            return True

        adapter._send = capture_send  # type: ignore[method-assign]
        await adapter._read_camera_visual(
            {"version": 1, "sessionId": "ainekio-01", "requestId": "req-1", "operation": "markInspected", "trackIds": ["t-mug"]}
        )
        self.assertEqual(sent[-1]["vision"]["markedTrackIds"], ["t-mug"])
        self.assertTrue(sent[-1]["vision"]["spatialCuriosity"]["trackedObjects"][0]["inspected"])
        self.assertTrue(adapter._observation()["state"]["spatialCuriosity"]["trackedObjects"][0]["inspected"])

        # Tipped body_event resets sector novelty map
        import inspect

        event_payload = {
            "t": "event",
            "name": "body_event",
            "robot_id": "ainekio-p4",
            "epoch": 2,
            "event_id": "ev-1",
            "data": {"kind": "tipped"},
        }
        for cb in gw.events:
            res = cb(event_payload)
            if inspect.isawaitable(res):
                await res
        reset_sc = adapter._observation()["state"]["spatialCuriosity"]
        self.assertEqual(reset_sc["trackedObjects"], [])
        self.assertIsNone(reset_sc["sectors"][1]["lastSeenSecAgo"])

    def test_low_confidence_non_person_detections_are_ignored(self) -> None:
        tracker = SpatialCuriosityTracker()
        robot = {"epoch": 1, "active_walk": None}
        tracker.snapshot("r1", robot, now=10.0, yaw_measurement={"available": True, "degrees": 0.0})
        tracker.record_camera_observation(
            "r1",
            1,
            now=10.5,
            recognition={
                "objects": [
                    {"label": "train", "score": 0.21, "trackId": "t-noise", "box": {"x": 0.4, "y": 0.4, "width": 0.2, "height": 0.2}},
                    {"label": "tvmonitor", "score": 0.78, "trackId": "t-tv", "box": {"x": 0.4, "y": 0.4, "width": 0.2, "height": 0.2}},
                ]
            },
            close_capture=True,
        )
        snap = tracker.snapshot("r1", robot, now=11.0, yaw_measurement={"available": True, "degrees": 0.0})
        assert snap is not None
        self.assertEqual([item["label"] for item in snap["trackedObjects"]], ["tvmonitor"])
        self.assertEqual(snap["sectors"][0]["objects"], ["tvmonitor"])


    def test_3d_metric_affordance_fusion_and_blocked_sectors(self) -> None:
        tracker = SpatialCuriosityTracker()
        robot = {"epoch": 1, "active_walk": None}
        yaw = {"available": True, "degrees": 0.0}
        values = [1.40] * 64
        # Object in right-center box (x=0.6..0.8, y=0.5..0.8 -> cols 4..6, rows 6..6) at 0.92m
        for r in range(5, 7):
            for c in range(4, 7):
                values[r * 8 + c] = 0.92
        locomotion = {
            "position": {
                "available": False,
                "reason": "single_frame_depth",
                "depthSpatial": {
                    "schema": "ainekio-depth-grid-v1",
                    "available": True,
                    "rows": 8,
                    "columns": 8,
                    "values": values,
                    "valid": [True] * 64,
                },
            }
        }
        tracker.snapshot("r1", robot, now=10.0, yaw_measurement=yaw, locomotion_measurement=locomotion)
        tracker.record_camera_observation(
            "r1",
            1,
            now=10.0,
            recognition={
                "objects": [
                    {"label": "traffic cone", "score": 0.91, "trackId": "cone-1", "box": {"x": 0.6, "y": 0.5, "width": 0.2, "height": 0.3}}
                ]
            },
            locomotion_measurement=locomotion,
            close_capture=False,
        )
        # Mark sector 4 as blocked (0.20m wall)
        tracker._robots["r1"].sectors[4].free_floor_meters = 0.20
        snap = tracker.snapshot("r1", robot, now=12.0, yaw_measurement=yaw, locomotion_measurement=locomotion)
        assert snap is not None
        cone = snap["trackedObjects"][0]
        self.assertEqual(cone["trackId"], "cone-1")
        self.assertEqual(cone["rangeMeters"], 0.92)
        self.assertIsNotNone(cone["bearingDeg"])
        self.assertIsNotNone(cone["relativeBearingDeg"])
        inspect_aff = [a for a in snap["affordances"] if a["kind"] == "inspect_object"]
        self.assertEqual(len(inspect_aff), 1)
        self.assertEqual(inspect_aff[0]["rangeMeters"], 0.92)
        self.assertEqual([b["sector"] for b in snap["blockedSectors"]], [4])

    def test_record_obstruction_blocks_sector_and_clears_on_fresh_open_depth(self) -> None:
        tracker = SpatialCuriosityTracker()
        robot = {"epoch": 1, "active_walk": None}
        yaw = {"available": True, "degrees": 90.0}  # sector 2
        stale_open_depth = {
            "position": {
                "available": False,
                "observedAt": "2026-12-09T20:31:00Z",
                "frameCounter": 10,
                "depthSpatial": {
                    "schema": "ainekio-depth-grid-v1",
                    "available": True,
                    "rows": 8,
                    "columns": 8,
                    "values": [1.50] * 64,
                    "valid": [True] * 64,
                },
            }
        }
        # Initial observation sees open floor at 1.50m in sector 2
        snap_before = tracker.snapshot("r1", robot, now=10.0, yaw_measurement=yaw, locomotion_measurement=stale_open_depth)
        assert snap_before is not None
        self.assertEqual(snap_before["currentSector"], 2)
        self.assertEqual(snap_before["blockedSectors"], [])
        self.assertIn(2, [s["sector"] for s in snap_before["openSectors"]])

        # Physical wall stall marks sector 2 obstructed (<= 0.25m < 0.35m)
        tracker.record_obstruction("r1", 1, now=12.0)

        # Even if stale pre-stall depth frame #10 is re-read before a new frame arrives,
        # sector 2 remains blocked and excluded from openSectors and explore_sector affordances.
        snap_blocked = tracker.snapshot("r1", robot, now=60.0, yaw_measurement=yaw, locomotion_measurement=stale_open_depth)
        assert snap_blocked is not None
        self.assertEqual([b["sector"] for b in snap_blocked["blockedSectors"]], [2])
        self.assertEqual(snap_blocked["blockedSectors"][0]["freeFloorMeters"], 0.25)
        self.assertNotIn(2, [s["sector"] for s in snap_blocked["openSectors"]])
        self.assertNotIn(
            "explore:s2",
            [a["id"] for a in snap_blocked["affordances"] if a["kind"] == "explore_sector"],
        )

        # A later fresh depthSpatial frame reporting >= 0.45m clearance re-opens sector 2
        fresh_open_depth = {
            "position": {
                "available": False,
                "observedAt": "2026-12-09T20:32:00Z",
                "frameCounter": 11,
                "depthSpatial": {
                    "schema": "ainekio-depth-grid-v1",
                    "available": True,
                    "rows": 8,
                    "columns": 8,
                    "values": [0.75] * 64,
                    "valid": [True] * 64,
                },
            }
        }
        snap_cleared = tracker.snapshot("r1", robot, now=65.0, yaw_measurement=yaw, locomotion_measurement=fresh_open_depth)
        assert snap_cleared is not None
        self.assertEqual(snap_cleared["blockedSectors"], [])
        self.assertIn(2, [s["sector"] for s in snap_cleared["openSectors"]])
        self.assertEqual(snap_cleared["sectors"][2]["freeFloorMeters"], 0.75)

    async def test_environment_adapter_locomotion_servo_stall_marks_sector_blocked(self) -> None:
        now_mono = 50.0
        now_utc = datetime(2026, 12, 9, 20, 31, 0, tzinfo=timezone.utc)
        active_walk: dict[str, object] | None = {"t": "intent", "name": "walk", "seq": 12}
        yaw_deg = 90.0
        imu_timestamp_us = 1000

        class StubGateway:
            instance_id = "gw-stall"

            def __init__(self) -> None:
                self.events = []

            def clock(self) -> float:
                return now_mono

            def subscribe_events(self, cb):
                self.events.append(cb)

            def subscribe_external_speech(self, cb):
                pass

            def subscribe_frames(self, cb):
                pass

            def subscribe_transcripts(self, cb):
                pass

            def status(self):
                return {
                    "robots": {
                        "ainekio-p4": {
                            "connected": True,
                            "connection_state": "online",
                            "epoch": 2,
                            "model": "v2-12servo",
                            "features": ["locomotion_v1", "command_deadline_v1"],
                            "capabilities": {"speaker": True, "microphone": True},
                            "active_walk": active_walk,
                            "status": {
                                "camera_ready": True,
                                "imu": {
                                    "available": True,
                                    "fresh": True,
                                    "frame": "body_nominal",
                                    "orientation_wxyz": _yaw_quaternion(yaw_deg),
                                    "received_at": now_utc.isoformat(),
                                    "timestamp_us": imu_timestamp_us,
                                    "boot_id": "b1",
                                },
                            },
                        }
                    }
                }

        gw = StubGateway()
        adapter = EnvironmentAdapter(
            gw,  # type: ignore[arg-type]
            EnvironmentAdapterConfig(
                token="secret-token",
                session_id="ainekio-01",
                receipt_path=":memory:",
            ),
            clock=lambda: now_mono,
            utcnow=lambda: now_utc,
        )
        adapter._bridge_ready = True
        sent: list[dict[str, object]] = []

        async def capture_send(payload, *, websocket=None):
            sent.append(payload)
            return True

        adapter._send = capture_send  # type: ignore[method-assign]

        # 1. Unreleased stall during active_walk marks sector 2 blocked without forwarding body_event.
        unreleased_stall = {
            "t": "event",
            "name": "body_event",
            "robot_id": "ainekio-p4",
            "epoch": 2,
            "event_id": "stall-1",
            "data": {
                "kind": "servo_stall",
                "outputs_released": False,
                "command_sequence": 12,
                "joints": [{"id": 5, "name": "rear_right_crank"}],
            },
        }
        await adapter._handle_gateway_event(unreleased_stall)
        self.assertEqual(sent, [])
        sc = adapter._observation()["state"]["spatialCuriosity"]
        self.assertEqual([b["sector"] for b in sc["blockedSectors"]], [2])
        self.assertNotIn(2, [s["sector"] for s in sc["openSectors"]])

        # 2. Released stall after gateway cleared active_walk (indicated via stopped_commands=["walk"])
        # at heading 180 deg (sector 4) also marks sector 4 blocked.
        active_walk = None
        yaw_deg = 180.0
        imu_timestamp_us = 2000
        released_stall = {
            "t": "event",
            "name": "body_event",
            "robot_id": "ainekio-p4",
            "epoch": 2,
            "event_id": "stall-2",
            "data": {
                "kind": "servo_stall",
                "outputs_released": True,
                "command_sequence": 13,
                "stopped_commands": ["walk"],
                "joints": [{"id": 8, "name": "front_left_crank"}],
            },
        }
        await adapter._handle_gateway_event(released_stall)
        sc2 = adapter._observation()["state"]["spatialCuriosity"]
        self.assertEqual([b["sector"] for b in sc2["blockedSectors"]], [2, 4])

        # 3. Non-locomotion stall (no active_walk, no locomotion imu.motion, no stopped walk)
        # at heading 270 deg (sector 6) does NOT mark sector 6 blocked.
        yaw_deg = 270.0
        imu_timestamp_us = 3000
        pose_stall = {
            "t": "event",
            "name": "body_event",
            "robot_id": "ainekio-p4",
            "epoch": 2,
            "event_id": "stall-3",
            "data": {
                "kind": "servo_stall",
                "outputs_released": False,
                "command_sequence": 14,
                "joints": [{"id": 1, "name": "rear_left_carrier"}],
            },
        }
        await adapter._handle_gateway_event(pose_stall)
        sc3 = adapter._observation()["state"]["spatialCuriosity"]
        self.assertEqual([b["sector"] for b in sc3["blockedSectors"]], [2, 4])

    def test_implausible_coco_labels_low_confidence_skybox_range_and_single_frame_flickers_are_filtered(self) -> None:
        self.assertIn("aeroplane", IMPLAUSIBLE_COMPANION_AFFORDANCE_LABELS)
        self.assertIn("fire hydrant", IMPLAUSIBLE_COMPANION_AFFORDANCE_LABELS)
        self.assertIn("baseball bat", IMPLAUSIBLE_COMPANION_AFFORDANCE_LABELS)

        tracker = SpatialCuriosityTracker()
        robot = {"epoch": 1, "active_walk": None}
        yaw = {"available": True, "degrees": 0.0}

        # Depth grid: far skybox (30.43m) on left, mid-distant (7.2m) in center-left,
        # room-scale (1.8m) on right.
        values = [1.8] * 64
        for r in range(8):
            for c in range(0, 2):
                values[r * 8 + c] = 30.43
            for c in range(2, 4):
                values[r * 8 + c] = 7.20
        locomotion = {
            "position": {
                "available": False,
                "reason": "single_frame_depth",
                "depthSpatial": {
                    "schema": "ainekio-depth-grid-v1",
                    "available": True,
                    "rows": 8,
                    "columns": 8,
                    "values": values,
                    "valid": [True] * 64,
                },
            }
        }

        tracker.snapshot("r1", robot, now=10.0, yaw_measurement=yaw, locomotion_measurement=locomotion)
        # Frame 1: implausible outdoor COCO labels, marginal 0.55 blip, 30.43m skybox ball,
        # 7.2m distant chair, and a single-frame 0.68 cup flicker.
        tracker.record_camera_observation(
            "r1",
            1,
            now=10.0,
            recognition={
                "objects": [
                    {"label": "aeroplane", "score": 0.92, "trackId": "11af2b:56", "box": {"x": 0.6, "y": 0.3, "width": 0.2, "height": 0.2}},
                    {"label": "fire hydrant", "score": 0.88, "trackId": "trk-hydrant", "box": {"x": 0.6, "y": 0.4, "width": 0.15, "height": 0.2}},
                    {"label": "baseball bat", "score": 0.71, "trackId": "trk-bat", "box": {"x": 0.6, "y": 0.4, "width": 0.15, "height": 0.2}},
                    {"label": "sports ball", "score": 0.55, "trackId": "trk-marginal", "box": {"x": 0.6, "y": 0.4, "width": 0.1, "height": 0.1}},
                    {"label": "sports ball", "score": 0.79, "trackId": "trk-skybox", "box": {"x": 0.05, "y": 0.2, "width": 0.1, "height": 0.1}},
                    {"label": "chair", "score": 0.82, "trackId": "trk-far-chair", "box": {"x": 0.26, "y": 0.3, "width": 0.15, "height": 0.2}},
                    {"label": "cup", "score": 0.68, "trackId": "trk-cup", "box": {"x": 0.6, "y": 0.4, "width": 0.12, "height": 0.15}},
                ]
            },
            locomotion_measurement=locomotion,
            close_capture=False,
        )
        snap1 = tracker.snapshot("r1", robot, now=10.2, yaw_measurement=yaw, locomotion_measurement=locomotion)
        assert snap1 is not None
        tracked_ids_1 = {item["trackId"] for item in snap1["trackedObjects"]}
        self.assertEqual(tracked_ids_1, {"trk-far-chair", "trk-cup"})
        self.assertEqual(snap1["sectors"][0]["objects"], ["chair", "cup"])
        # Neither the 7.2m far chair (> 6.0m) nor the single-frame 0.68 cup (sightings=1)
        # should hijack inspect_object affordances on frame 1!
        inspect_aff_1 = [a for a in snap1["affordances"] if a["kind"] == "inspect_object"]
        self.assertEqual(inspect_aff_1, [])

        # Frame 2 (0.2s later): cup persists -> sightings becomes 2 -> immediately promoted to inspect_object affordance,
        # while 7.2m far chair still stays excluded from room-scale inspect_object affordances (> 6.0m).
        tracker.record_camera_observation(
            "r1",
            1,
            now=10.4,
            recognition={
                "objects": [
                    {"label": "chair", "score": 0.82, "trackId": "trk-far-chair", "box": {"x": 0.26, "y": 0.3, "width": 0.15, "height": 0.2}},
                    {"label": "cup", "score": 0.68, "trackId": "trk-cup", "box": {"x": 0.6, "y": 0.4, "width": 0.12, "height": 0.15}},
                ]
            },
            locomotion_measurement=locomotion,
            close_capture=False,
        )
        snap2 = tracker.snapshot("r1", robot, now=10.5, yaw_measurement=yaw, locomotion_measurement=locomotion)
        assert snap2 is not None
        inspect_aff_2 = [a for a in snap2["affordances"] if a["kind"] == "inspect_object"]
        self.assertEqual([a["trackId"] for a in inspect_aff_2], ["trk-cup"])
        self.assertEqual(inspect_aff_2[0]["rangeMeters"], 1.8)


if __name__ == "__main__":
    unittest.main()
