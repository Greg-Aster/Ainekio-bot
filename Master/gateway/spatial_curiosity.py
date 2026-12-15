"""Attributed 8-sector spatial curiosity state for Body Control observations.

Tracks observed IMU yaw sectors (8 x 45 deg), recognized objects with inspection
state, measured GroundPlane/depth floor clearance when available, stationary
duration, and human-activity recency (utterances and person-presence transitions).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Mapping

SECTOR_COUNT = 8
SECTOR_WIDTH_DEG = 45.0
CAMERA_HFOV_DEG = 62.0
MAX_SECTOR_OBJECTS = 8
MAX_TRACKED_OBJECTS = 24
MIN_NON_PERSON_SCORE = 0.58
MAX_TRACKED_RANGE_METERS = 8.0
MAX_AFFORDANCE_RANGE_METERS = 6.0
HIGH_CONFIDENCE_SINGLE_FRAME_SCORE = 0.85
SIGHTING_PERSISTENCE_WINDOW_S = 5.0

# Out-of-context street, vehicle, wildlife, and bathroom-fixture COCO labels
# from passive RT-DETRv2 that frequently hallucinate on indoor geometry or
# dark skyboxes and must never become autonomous indoor companion affordances.
IMPLAUSIBLE_COMPANION_AFFORDANCE_LABELS: frozenset[str] = frozenset({
    "aeroplane",
    "airplane",
    "train",
    "boat",
    "bus",
    "truck",
    "car",
    "motorcycle",
    "motorbike",
    "traffic light",
    "fire hydrant",
    "stop sign",
    "parking meter",
    "surfboard",
    "snowboard",
    "skis",
    "skateboard",
    "baseball bat",
    "baseball glove",
    "tennis racket",
    "frisbee",
    "kite",
    "giraffe",
    "elephant",
    "zebra",
    "bear",
    "cow",
    "horse",
    "sheep",
    "toilet",
})


def normalize_heading_deg(degrees: float) -> float:
    wrapped = float(degrees) % 360.0
    if wrapped >= 359.95:
        return 0.0
    return round(wrapped, 1)


def sector_for_heading(degrees: float) -> int:
    wrapped = float(degrees) % 360.0
    return int(((wrapped + (SECTOR_WIDTH_DEG / 2.0)) % 360.0) // SECTOR_WIDTH_DEG) % SECTOR_COUNT


def sectors_within_camera_hfov(heading_deg: float, hfov_deg: float = CAMERA_HFOV_DEG) -> list[int]:
    half_fov = max(0.0, float(hfov_deg)) * 0.5
    current = sector_for_heading(heading_deg)
    covered: list[int] = []
    for sec_idx in range(SECTOR_COUNT):
        center_deg = sec_idx * SECTOR_WIDTH_DEG
        delta = ((center_deg - float(heading_deg) + 180.0) % 360.0) - 180.0
        if abs(delta) <= half_fov or sec_idx == current:
            covered.append(sec_idx)
    return covered


@dataclass
class _SectorRecord:
    sector: int
    center_deg: int
    last_seen_at: float | None = None
    free_floor_meters: float | None = None
    obstructed_depth_signature: tuple[object, ...] | None = None
    objects: list[str] = field(default_factory=list)


@dataclass
class _TrackedObjectRecord:
    track_id: str
    label: str
    sector: int
    inspected: bool
    last_seen_at: float
    bearing_deg: float | None = None
    relative_bearing_deg: float | None = None
    range_meters: float | None = None
    sightings: int = 1
    max_score: float | None = None
    close_capture_seen: bool = False


@dataclass
class _RobotSpatialRecord:
    epoch: int | None = None
    heading_deg: float | None = None
    current_sector: int | None = None
    last_motion_at: float = 0.0
    last_human_activity_at: float | None = None
    person_present: bool = False
    person_ids: frozenset[str] = field(default_factory=frozenset)
    last_depth_signature: tuple[object, ...] | None = None
    sectors: list[_SectorRecord] = field(
        default_factory=lambda: [
            _SectorRecord(sector=i, center_deg=i * 45) for i in range(SECTOR_COUNT)
        ]
    )
    tracked_objects: dict[str, _TrackedObjectRecord] = field(default_factory=dict)

    def reset_spatial(self, epoch: int | None, now: float) -> None:
        self.epoch = epoch
        self.heading_deg = None
        self.current_sector = None
        self.last_motion_at = now
        self.last_depth_signature = None
        self.sectors = [_SectorRecord(sector=i, center_deg=i * 45) for i in range(SECTOR_COUNT)]
        self.tracked_objects.clear()


class SpatialCuriosityTracker:
    """Maintains per-robot spatial sector memory without inventing unmeasured geometry."""

    def __init__(self) -> None:
        self._robots: dict[str, _RobotSpatialRecord] = {}

    def _record(self, robot_id: str, epoch: int | None, now: float) -> _RobotSpatialRecord:
        record = self._robots.get(robot_id)
        if record is None:
            record = _RobotSpatialRecord(epoch=epoch, last_motion_at=now)
            self._robots[robot_id] = record
        elif epoch is not None and record.epoch is not None and record.epoch != epoch:
            record.reset_spatial(epoch, now)
        elif epoch is not None and record.epoch is None:
            record.epoch = epoch
        return record

    def reset_placement(self, robot_id: str, epoch: int | None, now: float) -> None:
        record = self._robots.get(robot_id)
        if record is None:
            self._robots[robot_id] = _RobotSpatialRecord(epoch=epoch, last_motion_at=now)
            return
        record.reset_spatial(epoch, now)

    def record_human_activity(self, robot_id: str | None, now: float) -> None:
        if not robot_id:
            for record in self._robots.values():
                record.last_human_activity_at = now
            return
        record = self._record(robot_id, None, now)
        record.last_human_activity_at = now

    def record_motion(self, robot_id: str | None, epoch: int | None, now: float) -> None:
        if not robot_id:
            return
        record = self._record(robot_id, epoch, now)
        record.last_motion_at = now

    def record_obstruction(
        self,
        robot_id: str | None,
        epoch: int | None,
        now: float,
        *,
        heading_deg: float | None = None,
        max_free_floor_meters: float = 0.25,
    ) -> int | None:
        if not robot_id:
            return None
        record = self._record(robot_id, epoch, now)
        if (
            heading_deg is not None
            and isinstance(heading_deg, (int, float))
            and not isinstance(heading_deg, bool)
            and math.isfinite(float(heading_deg))
        ):
            target_sector: int | None = sector_for_heading(float(heading_deg))
        else:
            target_sector = record.current_sector
        if target_sector is None:
            return None
        clamped = round(max(0.0, float(max_free_floor_meters)), 2)
        sec = record.sectors[target_sector]
        sec.last_seen_at = now
        sec.free_floor_meters = (
            round(min(sec.free_floor_meters, clamped), 2)
            if sec.free_floor_meters is not None
            else clamped
        )
        sec.obstructed_depth_signature = record.last_depth_signature
        return target_sector

    def mark_inspected(self, robot_id: str | None, track_ids: list[str]) -> list[str]:
        if not robot_id:
            return []
        record = self._robots.get(robot_id)
        if record is None:
            return []
        marked: list[str] = []
        for raw in track_ids:
            if not isinstance(raw, str):
                continue
            tid = raw.strip()
            target = record.tracked_objects.get(tid)
            if target is not None:
                if (
                    record.heading_deg is not None
                    and target.bearing_deg is not None
                    and record.current_sector is not None
                    and target.sector != record.current_sector
                ):
                    rel_now = ((target.bearing_deg - record.heading_deg + 180.0) % 360.0) - 180.0
                    if abs(rel_now) > 50.0:
                        continue
                target.inspected = True
                marked.append(tid)
        return marked

    def record_camera_observation(
        self,
        robot_id: str | None,
        epoch: int | None,
        now: float,
        *,
        recognition: Mapping[str, object] | None = None,
        locomotion_measurement: Mapping[str, object] | None = None,
        close_capture: bool = False,
    ) -> None:
        if not robot_id:
            return
        record = self._record(robot_id, epoch, now)
        base_heading = record.heading_deg
        current_sector = record.current_sector
        if base_heading is not None:
            for sec_idx in sectors_within_camera_hfov(base_heading):
                record.sectors[sec_idx].last_seen_at = now
        elif current_sector is not None:
            record.sectors[current_sector].last_seen_at = now

        objects = recognition.get("objects") if isinstance(recognition, Mapping) else None
        if not isinstance(objects, list):
            return

        person_now = False
        seen_person_ids: set[str] = set()
        sector_labels: dict[int, list[str]] = {}
        seen_track_ids: set[str] = set()

        for item in objects:
            if not isinstance(item, Mapping):
                continue
            label = item.get("label")
            if not isinstance(label, str) or not label.strip():
                continue
            label = label.strip()
            lowered_label = label.lower()
            if lowered_label in {"unknown", "none", "null", "undefined", "n/a"} or lowered_label.startswith(
                ("unknown_", "unknown-", "unknown ")
            ):
                continue
            if lowered_label != "person" and lowered_label in IMPLAUSIBLE_COMPANION_AFFORDANCE_LABELS:
                continue
            score = item.get("score")
            score_val = (
                float(score)
                if isinstance(score, (int, float)) and not isinstance(score, bool) and math.isfinite(float(score))
                else None
            )
            if lowered_label != "person" and score_val is not None and score_val < MIN_NON_PERSON_SCORE:
                continue
            box = item.get("box") if isinstance(item.get("box"), Mapping) else None
            cx = 0.5
            area = 0.0
            if box is not None:
                bx = box.get("x")
                bw = box.get("width")
                bh = box.get("height")
                if all(isinstance(v, (int, float)) and math.isfinite(v) for v in (bx, bw, bh)):
                    cx = float(bx) + float(bw) * 0.5
                    area = float(bw) * float(bh)
            rel_bearing_deg = round(-(cx - 0.5) * CAMERA_HFOV_DEG, 1)
            abs_bearing_deg: float | None = None
            if base_heading is not None:
                bearing_deg = base_heading + rel_bearing_deg
                abs_bearing_deg = normalize_heading_deg(bearing_deg)
                # Note: IMU yaw positive is CCW (left); image x=0 is left, x=1 is right.
                obj_sector = sector_for_heading(bearing_deg)
            elif current_sector is not None:
                obj_sector = current_sector
            else:
                obj_sector = 0

            box_range = _extract_box_range_meters(box, locomotion_measurement)
            if lowered_label != "person" and box_range is not None and box_range > MAX_TRACKED_RANGE_METERS:
                continue

            if lowered_label == "person":
                person_now = True
                identity = item.get("identity")
                if isinstance(identity, Mapping) and isinstance(identity.get("personId"), str):
                    seen_person_ids.add(identity["personId"])
            else:
                labels = sector_labels.setdefault(obj_sector, [])
                if label not in labels and len(labels) < MAX_SECTOR_OBJECTS:
                    labels.append(label)

            raw_track = item.get("trackId")
            track_id = (
                raw_track.strip()
                if isinstance(raw_track, str) and raw_track.strip()
                else f"{label}@s{obj_sector}"
            )
            if lowered_label != "person":
                seen_track_ids.add(track_id)
                auto_inspected = bool(
                    close_capture and area >= 0.08 and 0.2 <= cx <= 0.8
                )
                existing = record.tracked_objects.get(track_id)
                prior_match = existing
                if prior_match is None:
                    for candidate in record.tracked_objects.values():
                        if (
                            candidate.label.lower() == lowered_label
                            and candidate.sector == obj_sector
                            and 0.0 <= (now - candidate.last_seen_at) <= SIGHTING_PERSISTENCE_WINDOW_S
                        ):
                            prior_match = candidate
                            break
                if existing is not None:
                    next_sightings = existing.sightings + 1
                elif prior_match is not None:
                    next_sightings = prior_match.sightings + 1
                else:
                    next_sightings = 1
                prev_max_score = prior_match.max_score if prior_match is not None else None
                if score_val is not None and prev_max_score is not None:
                    next_max_score: float | None = max(prev_max_score, score_val)
                else:
                    next_max_score = score_val if score_val is not None else prev_max_score
                record.tracked_objects[track_id] = _TrackedObjectRecord(
                    track_id=track_id,
                    label=label,
                    sector=obj_sector,
                    inspected=bool((existing and existing.inspected) or auto_inspected),
                    last_seen_at=now,
                    bearing_deg=abs_bearing_deg if abs_bearing_deg is not None else (existing.bearing_deg if existing else None),
                    relative_bearing_deg=rel_bearing_deg,
                    range_meters=box_range if box_range is not None else (existing.range_meters if existing else None),
                    sightings=next_sightings,
                    max_score=next_max_score,
                    close_capture_seen=bool((prior_match and prior_match.close_capture_seen) or close_capture),
                )

        if current_sector is not None:
            record.sectors[current_sector].objects = list(sector_labels.get(current_sector, []))
            for tid in [
                key
                for key, entry in record.tracked_objects.items()
                if entry.sector == current_sector and key not in seen_track_ids
            ]:
                del record.tracked_objects[tid]

        for sec_idx, labels in sector_labels.items():
            sector_entry = record.sectors[sec_idx]
            sector_entry.last_seen_at = now
            if sec_idx == current_sector:
                sector_entry.objects = list(labels)
            else:
                merged = list(labels)
                for prev in sector_entry.objects:
                    if prev not in merged and len(merged) < MAX_SECTOR_OBJECTS:
                        merged.append(prev)
                sector_entry.objects = merged

        if len(record.tracked_objects) > MAX_TRACKED_OBJECTS:
            ordered = sorted(
                record.tracked_objects.values(),
                key=lambda entry: entry.last_seen_at,
                reverse=True,
            )[:MAX_TRACKED_OBJECTS]
            record.tracked_objects = {entry.track_id: entry for entry in ordered}

        frozen_ids = frozenset(seen_person_ids)
        if person_now != record.person_present or (frozen_ids and frozen_ids != record.person_ids):
            record.last_human_activity_at = now
        record.person_present = person_now
        if person_now:
            record.person_ids = frozen_ids
        else:
            record.person_ids = frozenset()

    def snapshot(
        self,
        robot_id: str | None,
        robot: Mapping[str, object] | None,
        *,
        now: float,
        yaw_measurement: Mapping[str, object] | None = None,
        locomotion_measurement: Mapping[str, object] | None = None,
        freestyle_status: Mapping[str, object] | None = None,
    ) -> dict[str, object] | None:
        if not robot_id or robot is None:
            return None
        epoch = robot.get("epoch") if isinstance(robot.get("epoch"), int) else None
        record = self._record(robot_id, epoch, now)

        if (
            isinstance(yaw_measurement, Mapping)
            and yaw_measurement.get("available") is True
            and isinstance(yaw_measurement.get("degrees"), (int, float))
            and math.isfinite(float(yaw_measurement["degrees"]))
        ):
            record.heading_deg = normalize_heading_deg(float(yaw_measurement["degrees"]))
            record.current_sector = sector_for_heading(record.heading_deg)
        else:
            record.heading_deg = None
            record.current_sector = None

        active_walk = robot.get("active_walk")
        freestyle_running = (
            isinstance(freestyle_status, Mapping)
            and freestyle_status.get("active") is True
        )
        if active_walk or freestyle_running:
            record.last_motion_at = now

        if record.current_sector is not None and isinstance(locomotion_measurement, Mapping):
            floor_dist = _extract_free_floor_meters(locomotion_measurement)
            if floor_dist is not None:
                depth_sig = _depth_measurement_signature(locomotion_measurement)
                if depth_sig is not None:
                    record.last_depth_signature = depth_sig
                sec = record.sectors[record.current_sector]
                if not (
                    sec.obstructed_depth_signature is not None
                    and depth_sig == sec.obstructed_depth_signature
                ):
                    sec.free_floor_meters = floor_dist
                    sec.obstructed_depth_signature = None

        seconds_stationary = round(max(0.0, now - record.last_motion_at), 1)
        seconds_since_human = (
            round(max(0.0, now - record.last_human_activity_at), 1)
            if record.last_human_activity_at is not None
            else None
        )

        def _current_relative_bearing(item: _TrackedObjectRecord) -> float | None:
            if item.bearing_deg is not None and record.heading_deg is not None:
                return round(((item.bearing_deg - record.heading_deg + 180.0) % 360.0) - 180.0, 1)
            return item.relative_bearing_deg

        tracked = [
            {
                "trackId": item.track_id,
                "label": item.label,
                "sector": item.sector,
                "inspected": item.inspected,
                "lastSeenSecAgo": round(max(0.0, now - item.last_seen_at), 1),
                **({"bearingDeg": item.bearing_deg} if item.bearing_deg is not None else {}),
                **({"relativeBearingDeg": rel_b} if (rel_b := _current_relative_bearing(item)) is not None else {}),
                **({"rangeMeters": item.range_meters} if item.range_meters is not None else {}),
            }
            for item in sorted(
                record.tracked_objects.values(),
                key=lambda entry: (entry.inspected, -entry.last_seen_at, entry.track_id),
            )
        ]

        affordances: list[dict[str, object]] = []
        for item in sorted(
            record.tracked_objects.values(),
            key=lambda entry: (entry.inspected, entry.range_meters if entry.range_meters is not None else 99.0, entry.track_id),
        ):
            if item.range_meters is not None and item.range_meters > MAX_AFFORDANCE_RANGE_METERS:
                continue
            confident_single_frame = (
                item.max_score is not None and item.max_score >= HIGH_CONFIDENCE_SINGLE_FRAME_SCORE
            )
            if item.sightings < 2 and not item.close_capture_seen and not confident_single_frame:
                continue
            sec_floor = record.sectors[item.sector].free_floor_meters
            age_s = max(0.0, now - item.last_seen_at)
            novelty = round((0.85 if not item.inspected else 0.15) + min(0.15, age_s / 600.0), 2)
            rel_b = _current_relative_bearing(item)
            affordances.append(
                {
                    "id": f"inspect:{item.track_id}",
                    "kind": "inspect_object",
                    "target": item.label,
                    "trackId": item.track_id,
                    "sector": item.sector,
                    "inspected": item.inspected,
                    **({"bearingDeg": item.bearing_deg} if item.bearing_deg is not None else {}),
                    **({"relativeBearingDeg": rel_b} if rel_b is not None else {}),
                    **({"rangeMeters": item.range_meters} if item.range_meters is not None else {}),
                    **({"clearanceMeters": sec_floor} if sec_floor is not None else {}),
                    "noveltyScore": novelty,
                }
            )

        blocked_sectors: list[dict[str, object]] = []
        open_sectors: list[dict[str, object]] = []
        for sec in record.sectors:
            seen_ago = round(max(0.0, now - sec.last_seen_at), 1) if sec.last_seen_at is not None else None
            if sec.free_floor_meters is not None and sec.free_floor_meters < 0.35:
                blocked_sectors.append(
                    {
                        "sector": sec.sector,
                        "centerDeg": sec.center_deg,
                        "freeFloorMeters": sec.free_floor_meters,
                    }
                )
                continue
            if sec.last_seen_at is None or (seen_ago is not None and seen_ago >= 45.0):
                sec_novelty = 0.9 if sec.last_seen_at is None else round(min(0.8, 0.35 + (seen_ago or 0.0) / 300.0), 2)
                affordances.append(
                    {
                        "id": f"explore:s{sec.sector}",
                        "kind": "explore_sector",
                        "target": f"sector_{sec.sector}_{sec.center_deg}deg",
                        "sector": sec.sector,
                        "bearingDeg": float(sec.center_deg),
                        **({"clearanceMeters": sec.free_floor_meters} if sec.free_floor_meters is not None else {}),
                        "noveltyScore": sec_novelty,
                    }
                )
            if sec.free_floor_meters is None or sec.free_floor_meters >= 0.45:
                open_sectors.append(
                    {
                        "sector": sec.sector,
                        "centerDeg": sec.center_deg,
                        "observed": sec.last_seen_at is not None,
                        **({"freeFloorMeters": sec.free_floor_meters} if sec.free_floor_meters is not None else {}),
                        **({"lastSeenSecAgo": seen_ago} if seen_ago is not None else {}),
                    }
                )

        affordances.sort(key=lambda entry: (-float(entry.get("noveltyScore", 0.0)), str(entry.get("id", ""))))
        obstacle_ring = (
            _extract_egocentric_obstacle_ring(locomotion_measurement)
            if isinstance(locomotion_measurement, Mapping)
            else None
        )

        return {
            "headingDeg": record.heading_deg,
            "currentSector": record.current_sector,
            "secondsStationary": seconds_stationary,
            "secondsSinceHumanActivity": seconds_since_human,
            "sectors": [
                {
                    "sector": sec.sector,
                    "centerDeg": sec.center_deg,
                    "lastSeenSecAgo": (
                        round(max(0.0, now - sec.last_seen_at), 1)
                        if sec.last_seen_at is not None
                        else None
                    ),
                    "freeFloorMeters": sec.free_floor_meters,
                    "objects": list(sec.objects),
                }
                for sec in record.sectors
            ],
            "trackedObjects": tracked,
            "affordances": affordances[:10],
            "blockedSectors": blocked_sectors,
            "openSectors": open_sectors,
            **({"egocentricObstacleRing": obstacle_ring} if obstacle_ring is not None else {}),
        }


def _extract_box_range_meters(
    box: Mapping[str, object] | None,
    locomotion_measurement: Mapping[str, object] | None,
) -> float | None:
    if box is None or not isinstance(locomotion_measurement, Mapping):
        return None
    bx = box.get("x")
    by = box.get("y")
    bw = box.get("width")
    bh = box.get("height")
    if not all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in (bx, by, bw, bh)):
        return None
    position = locomotion_measurement.get("position")
    if not isinstance(position, Mapping) or position.get("reason") == "measurement_session_changed":
        return None
    depth_spatial = position.get("depthSpatial")
    if not (
        isinstance(depth_spatial, Mapping)
        and depth_spatial.get("available") is True
        and depth_spatial.get("schema") == "ainekio-depth-grid-v1"
        and depth_spatial.get("rows") == 8
        and depth_spatial.get("columns") == 8
    ):
        return None
    values = depth_spatial.get("values")
    valid = depth_spatial.get("valid")
    if not (isinstance(values, list) and isinstance(valid, list) and len(values) >= 64 and len(valid) >= 64):
        return None
    x0 = max(0, min(7, int(math.floor(float(bx) * 8.0))))
    x1 = max(x0, min(7, int(math.floor((float(bx) + float(bw)) * 8.0))))
    y_mid = float(by) + float(bh) * 0.5
    y0 = max(0, min(7, int(math.floor(y_mid * 8.0))))
    y1 = max(y0, min(7, int(math.floor((float(by) + float(bh)) * 8.0))))
    samples: list[float] = []
    for row in range(y0, y1 + 1):
        for col in range(x0, x1 + 1):
            idx = row * 8 + col
            val = values[idx]
            if valid[idx] is True and isinstance(val, (int, float)) and math.isfinite(float(val)) and float(val) > 0:
                samples.append(float(val))
    if not samples:
        return None
    samples.sort()
    mid = len(samples) // 2
    median = samples[mid] if len(samples) % 2 == 1 else (samples[mid - 1] + samples[mid]) * 0.5
    return round(median, 2)


def _extract_egocentric_obstacle_ring(
    locomotion_measurement: Mapping[str, object],
) -> dict[str, object] | None:
    position = locomotion_measurement.get("position")
    ring: object = None
    if isinstance(position, Mapping):
        if position.get("reason") == "measurement_session_changed":
            return None
        ring = position.get("egocentricObstacleRing")
    if ring is None:
        ring = locomotion_measurement.get("egocentricObstacleRing")
    if not (
        isinstance(ring, Mapping)
        and ring.get("schema") == "ainekio-egocentric-ring-v1"
        and isinstance(ring.get("sectors"), list)
        and len(ring["sectors"]) == 12
    ):
        return None
    return {
        "schema": "ainekio-egocentric-ring-v1",
        "available": bool(ring.get("available")),
        "sectorCount": int(ring.get("sectorCount", 12)),
        "sectorWidthDeg": float(ring.get("sectorWidthDeg", 30.0)),
        "minClearanceMetres": ring.get("minClearanceMetres"),
        "nearestSector": ring.get("nearestSector"),
        "nearestBearingDeg": ring.get("nearestBearingDeg"),
        "sectors": [dict(sec) for sec in ring["sectors"] if isinstance(sec, Mapping)],
    }


def _extract_ring_forward_clearance_meters(
    locomotion_measurement: Mapping[str, object],
) -> float | None:
    ring = _extract_egocentric_obstacle_ring(locomotion_measurement)
    if ring is None or ring.get("available") is not True:
        return None
    forward_distances: list[float] = []
    for entry in ring["sectors"]:
        if entry.get("sector") not in (0, 1, 11):
            continue
        dist = entry.get("distanceMetres")
        if (
            isinstance(dist, (int, float))
            and not isinstance(dist, bool)
            and math.isfinite(float(dist))
            and float(dist) >= 0.0
        ):
            forward_distances.append(float(dist))
    return min(forward_distances) if forward_distances else None


def _extract_free_floor_meters(locomotion_measurement: Mapping[str, object]) -> float | None:
    ring_forward = _extract_ring_forward_clearance_meters(locomotion_measurement)
    position = locomotion_measurement.get("position")
    if isinstance(position, Mapping):
        if position.get("available") is True:
            for key in ("freeFloorMeters", "forwardClearanceMeters", "maxGroundRangeMeters"):
                val = position.get(key)
                if isinstance(val, (int, float)) and math.isfinite(float(val)) and float(val) >= 0:
                    clearance = float(val)
                    if ring_forward is not None:
                        clearance = min(clearance, ring_forward)
                    return round(clearance, 2)
        if position.get("reason") != "measurement_session_changed":
            depth_spatial = position.get("depthSpatial")
            if (
                isinstance(depth_spatial, Mapping)
                and depth_spatial.get("available") is True
                and depth_spatial.get("schema") == "ainekio-depth-grid-v1"
                and depth_spatial.get("rows") == 8
                and depth_spatial.get("columns") == 8
            ):
                values = depth_spatial.get("values")
                valid = depth_spatial.get("valid")
                if isinstance(values, list) and isinstance(valid, list) and len(values) >= 64 and len(valid) >= 64:
                    samples: list[float] = []
                    for row in (2, 3, 4, 5):
                        for col in (2, 3, 4, 5):
                            idx = row * 8 + col
                            val = values[idx]
                            if (
                                valid[idx] is True
                                and isinstance(val, (int, float))
                                and not isinstance(val, bool)
                                and math.isfinite(float(val))
                                and float(val) > 0
                            ):
                                samples.append(float(val))
                    if samples:
                        samples.sort()
                        if len(samples) >= 4:
                            clearance = samples[int((len(samples) - 1) * 0.25)]
                        else:
                            mid = len(samples) // 2
                            clearance = samples[mid] if len(samples) % 2 == 1 else (samples[mid - 1] + samples[mid]) * 0.5
                        if ring_forward is not None:
                            clearance = min(clearance, ring_forward)
                        return round(clearance, 2)
    if ring_forward is not None:
        return round(ring_forward, 2)
    target = locomotion_measurement.get("target")
    if isinstance(target, Mapping) and target.get("available") is True:
        val = target.get("distanceMeters", target.get("rangeMeters"))
        if isinstance(val, (int, float)) and math.isfinite(float(val)) and float(val) >= 0:
            return round(float(val), 2)
    return None


def _depth_measurement_signature(
    locomotion_measurement: Mapping[str, object],
) -> tuple[object, ...] | None:
    position = locomotion_measurement.get("position")
    pos = position if isinstance(position, Mapping) else {}
    target = locomotion_measurement.get("target")
    tgt = target if isinstance(target, Mapping) else {}
    pos_ts = pos.get("frameTimestamp") if pos.get("frameTimestamp") is not None else pos.get("observedAt")
    signature = (
        pos.get("frameId"),
        pos.get("frameCounter"),
        pos_ts,
        tgt.get("frameId"),
        tgt.get("observedAt"),
    )
    return signature if any(item is not None for item in signature) else None
