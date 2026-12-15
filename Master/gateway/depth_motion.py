"""Optional host depth/odometry worker. No robot command or movement authority."""
from __future__ import annotations

import base64
import json
import math
import os
from pathlib import Path
import subprocess
import sys

# Capture the launcher allocation before recognition initializes Ultralytics.
# Its CPU device selection mutates CUDA_VISIBLE_DEVICES in the gateway process;
# that must not change the separate depth worker's device allocation.
_LAUNCH_CUDA_VISIBLE_DEVICES = os.environ.get("CUDA_VISIBLE_DEVICES")


def rigid(value):
    """Shared camera-to-body rigid-transform validation; no vision runtime."""
    import numpy as np
    transform = np.asarray(value, dtype=float)
    if transform.shape != (4, 4) or not np.isfinite(transform).all():
        raise ValueError("cameraToBody must be a finite (4, 4) array")
    rotation = transform[:3, :3]
    if not np.allclose(transform[3], [0, 0, 0, 1]) or not np.allclose(rotation.T @ rotation, np.eye(3), atol=1e-6) or not np.isclose(np.linalg.det(rotation), 1):
        raise ValueError("cameraToBody must be a rigid transform: body x forward, y left, z up; camera OpenCV axes")
    return transform


def align_source_gray(old_gray, target_gray):
    """Align a grayscale source image to target_gray dimensions when aspect matches."""
    import cv2
    if old_gray is None or old_gray.ndim != 2 or old_gray.shape[0] <= 0 or old_gray.shape[1] <= 0:
        return None
    if target_gray is None or target_gray.ndim != 2 or target_gray.shape[0] <= 0 or target_gray.shape[1] <= 0:
        return None
    if old_gray.shape == target_gray.shape:
        return old_gray
    old_aspect = old_gray.shape[1] / old_gray.shape[0]
    target_aspect = target_gray.shape[1] / target_gray.shape[0]
    if abs(old_aspect - target_aspect) > 0.03:
        return None
    interp = cv2.INTER_AREA if old_gray.shape[1] > target_gray.shape[1] else cv2.INTER_LINEAR
    return cv2.resize(old_gray, (target_gray.shape[1], target_gray.shape[0]), interpolation=interp)


def _track_local_contact(old_gray, new_gray, px, py):
    """Track a pixel using local forward-backward pyramidal Lucas-Kanade."""
    import cv2
    import numpy as np

    h_img, w_img = new_gray.shape[:2]
    center = np.array([[[px, py]]], dtype=np.float32)
    tracked, valid, err = cv2.calcOpticalFlowPyrLK(old_gray, new_gray, center, None)
    if tracked is not None and valid is not None and valid[0, 0]:
        tx, ty = float(tracked[0, 0, 0]), float(tracked[0, 0, 1])
        fwd_err = float(err[0, 0]) if err is not None else 0.0
        if math.isfinite(tx) and math.isfinite(ty) and math.isfinite(fwd_err) and fwd_err <= 25.0:
            back, back_valid, _ = cv2.calcOpticalFlowPyrLK(new_gray, old_gray, tracked, None)
            if back is not None and back_valid is not None and back_valid[0, 0]:
                fb_err = math.hypot(float(back[0, 0, 0]) - px, float(back[0, 0, 1]) - py)
                if fb_err <= 3.0:
                    return (tx, ty)

    patch = np.array(
        [
            [np.clip(px + dx, 0.0, max(0.0, w_img - 1.0)), np.clip(py + dy, 0.0, max(0.0, h_img - 1.0))]
            for dy in (-6.0, 0.0, 6.0)
            for dx in (-6.0, 0.0, 6.0)
        ],
        dtype=np.float32,
    ).reshape(-1, 1, 2)
    tracked, valid, err = cv2.calcOpticalFlowPyrLK(old_gray, new_gray, patch, None)
    if tracked is None or valid is None:
        return None
    back, back_valid, _ = cv2.calcOpticalFlowPyrLK(new_gray, old_gray, tracked, None)
    if back is None or back_valid is None:
        return None
    consistent_shifts = []
    for idx in range(patch.shape[0]):
        if not (valid[idx, 0] and back_valid[idx, 0]):
            continue
        tx, ty = float(tracked[idx, 0, 0]), float(tracked[idx, 0, 1])
        fwd_err = float(err[idx, 0]) if err is not None else 0.0
        if not (math.isfinite(tx) and math.isfinite(ty) and math.isfinite(fwd_err) and fwd_err <= 25.0):
            continue
        if not (0.0 <= tx < w_img and 0.0 <= ty < h_img):
            continue
        fb_err = math.hypot(float(back[idx, 0, 0]) - float(patch[idx, 0, 0]), float(back[idx, 0, 1]) - float(patch[idx, 0, 1]))
        if fb_err <= 3.5:
            consistent_shifts.append((tx - float(patch[idx, 0, 0]), ty - float(patch[idx, 0, 1])))
    if not consistent_shifts:
        return None
    shifts = np.asarray(consistent_shifts, dtype=np.float64)
    return (px + float(np.median(shifts[:, 0])), py + float(np.median(shifts[:, 1])))


def _track_global_scene_contact(old_gray, new_gray, px, py):
    """Establish correspondence for a low-texture pixel from verified global scene features.

    Requires strong visual corners across the frame pair so blank/occluded or
    uncorresponded scenes still report correspondence lost rather than inventing motion.
    """
    import cv2
    import numpy as np

    h_img, w_img = new_gray.shape[:2]
    corners = cv2.goodFeaturesToTrack(
        old_gray,
        maxCorners=160,
        qualityLevel=0.01,
        minDistance=12,
        blockSize=7,
    )
    if corners is None or len(corners) < 8:
        return None
    fwd, fwd_ok, fwd_err = cv2.calcOpticalFlowPyrLK(old_gray, new_gray, corners, None)
    if fwd is None or fwd_ok is None:
        return None
    bwd, bwd_ok, _ = cv2.calcOpticalFlowPyrLK(new_gray, old_gray, fwd, None)
    if bwd is None or bwd_ok is None:
        return None

    src_list = []
    dst_list = []
    for idx in range(len(corners)):
        if not (fwd_ok[idx, 0] and bwd_ok[idx, 0]):
            continue
        sx, sy = float(corners[idx, 0, 0]), float(corners[idx, 0, 1])
        tx, ty = float(fwd[idx, 0, 0]), float(fwd[idx, 0, 1])
        err_val = float(fwd_err[idx, 0]) if fwd_err is not None else 0.0
        if not (math.isfinite(tx) and math.isfinite(ty) and math.isfinite(err_val) and err_val <= 25.0):
            continue
        if not (0.0 <= tx < w_img and 0.0 <= ty < h_img):
            continue
        fb_err = math.hypot(float(bwd[idx, 0, 0]) - sx, float(bwd[idx, 0, 1]) - sy)
        if fb_err <= 2.5:
            src_list.append((sx, sy))
            dst_list.append((tx, ty))

    if len(src_list) < 8 or (len(src_list) / len(corners)) < 0.25:
        return None

    src_pts = np.asarray(src_list, dtype=np.float64)
    dst_pts = np.asarray(dst_list, dtype=np.float64)
    shifts = dst_pts - src_pts
    norms = np.hypot(shifts[:, 0], shifts[:, 1])

    # Verified stationary camera across well-distributed scene corners + photometric continuity.
    if float(np.median(norms)) <= 1.0 and float(np.mean(norms <= 1.5)) >= 0.75:
        mad = float(np.mean(np.abs(old_gray.astype(np.float32) - new_gray.astype(np.float32))))
        if mad <= 8.0:
            return (px + float(np.median(shifts[:, 0])), py + float(np.median(shifts[:, 1])))

    if len(src_pts) < 10:
        return None

    affine_pt = None
    affine_m, affine_mask = cv2.estimateAffinePartial2D(
        src_pts, dst_pts, method=cv2.RANSAC, ransacReprojThreshold=3.0
    )
    if affine_m is not None and affine_mask is not None and np.isfinite(affine_m).all():
        inliers = affine_mask.ravel().astype(bool)
        inlier_count = int(inliers.sum())
        if inlier_count >= 10 and (inlier_count / len(src_pts)) >= 0.50:
            scale = math.hypot(float(affine_m[0, 0]), float(affine_m[1, 0]))
            rot_deg = abs(math.degrees(math.atan2(float(affine_m[1, 0]), float(affine_m[0, 0]))))
            pred = (src_pts[inliers] @ affine_m[:, :2].T) + affine_m[:, 2]
            med_err = float(np.median(np.linalg.norm(pred - dst_pts[inliers], axis=1)))
            if 0.75 <= scale <= 1.35 and rot_deg <= 35.0 and med_err <= 2.5:
                mapped = affine_m[:, :2] @ np.array([px, py], dtype=np.float64) + affine_m[:, 2]
                if np.isfinite(mapped).all():
                    affine_pt = (float(mapped[0]), float(mapped[1]))

    homography, h_mask = cv2.findHomography(src_pts, dst_pts, cv2.RANSAC, 3.0)
    if homography is not None and h_mask is not None and np.isfinite(homography).all():
        h_inliers = h_mask.ravel().astype(bool)
        h_count = int(h_inliers.sum())
        if h_count >= 10 and (h_count / len(src_pts)) >= 0.55:
            det = abs(float(np.linalg.det(homography[:2, :2])))
            src_h = np.column_stack([src_pts[h_inliers], np.ones(h_count)])
            proj_h = src_h @ homography.T
            if np.all(proj_h[:, 2] > 0.25):
                pred_h = proj_h[:, :2] / proj_h[:, 2, None]
                h_med_err = float(np.median(np.linalg.norm(pred_h - dst_pts[h_inliers], axis=1)))
                vec = homography @ np.array([px, py, 1.0], dtype=np.float64)
                if 0.5 <= det <= 2.0 and h_med_err <= 2.0 and 0.5 <= float(vec[2]) <= 2.0:
                    hx, hy = float(vec[0] / vec[2]), float(vec[1] / vec[2])
                    if math.isfinite(hx) and math.isfinite(hy):
                        if affine_pt is None:
                            return (hx, hy)
                        max_div = max(12.0, 0.5 * float(np.percentile(norms, 90)))
                        if math.hypot(hx - affine_pt[0], hy - affine_pt[1]) <= max_div:
                            return (hx, hy)

    return affine_pt


def track_ground_contact(old_gray, new_gray, pixel, *, allow_global=True):
    """Track a selected contact pixel from old_gray to new_gray.

    Uses local forward-backward Lucas-Kanade first so textured targets retain exact
    local parallax. When the target sits on a low-texture surface (such as a dark floor)
    and allow_global is True, falls back to verified global scene corner correspondence
    (stationary verification or bounded RANSAC geometric motion).
    """
    if old_gray is None or new_gray is None or old_gray.ndim != 2 or old_gray.shape != new_gray.shape:
        return None
    if old_gray.shape[0] <= 0 or old_gray.shape[1] <= 0:
        return None
    px, py = float(pixel[0]), float(pixel[1])
    if not (math.isfinite(px) and math.isfinite(py)):
        return None
    local = _track_local_contact(old_gray, new_gray, px, py)
    if local is not None:
        return local
    if not allow_global:
        return None
    return _track_global_scene_contact(old_gray, new_gray, px, py)


def frame_attitude(samples, metadata):
    """Interpolate device-clock attitude at CSI completion, never receipt time."""
    import numpy as np
    metadata = metadata or {}
    stamp, boot = metadata.get("frame_completed_us"), metadata.get("boot_id")
    base = dict(available=False, frame_completed_us=stamp, boot_id=boot,
                time_basis="csi-transfer-completion", exposure_alignment_verified=False)
    if type(stamp) is not int or stamp <= 0 or type(boot) is not int or boot < 0:
        return dict(base, reason="Camera has no device frame completion timestamp/boot identity")
    before = after = None
    for sample in samples:
        if sample.get("boot_id") != boot:
            continue
        t = sample.get("timestamp_us")
        if type(t) is not int:
            continue
        if t <= stamp:
            before = sample
        if t >= stamp:
            after = sample
            break
    if before is None or after is None:
        return dict(base, reason="No same-boot IMU samples bracket camera frame completion")
    if any(not s.get("available") for s in (before,after)):
        return dict(base, reason="Camera IMU bracket contains unavailable fused attitude")
    q = np.asarray([s.get("orientation_wxyz") for s in (before,after)], dtype=float)
    if q.shape != (2,4) or not np.isfinite(q).all() or np.any(np.linalg.norm(q,axis=1) == 0):
        return dict(base, reason="Camera IMU bracket has invalid quaternion")
    q /= np.linalg.norm(q,axis=1)[:,None]
    dot = float(q[0] @ q[1])
    if dot < 0:
        q[1] *= -1; dot = -dot
    interval = after["timestamp_us"]-before["timestamp_us"]
    fraction = (stamp-before["timestamp_us"])/interval if interval else 0.
    angle = np.arccos(np.clip(dot,-1,1))
    if abs(np.sin(angle)) < 1e-8:
        value = (1-fraction)*q[0]+fraction*q[1]
    else:
        value = (np.sin((1-fraction)*angle)*q[0]+np.sin(fraction*angle)*q[1])/np.sin(angle)
    value /= np.linalg.norm(value)
    return dict(base, available=True, orientation_wxyz=value.tolist(),
                bracket_us=[before["timestamp_us"],after["timestamp_us"]],
                bracket_quality=[{key:s.get(key) for key in ("fresh","startup","gyro_recovery",
                    "acceleration_recovery","accelerometer_ignored")} for s in (before,after)])


def spatial_depth(depth, intrinsics, *, units, scale_source, intrinsics_source,
                  camera_to_body=None, extrinsics_source="unavailable",
                  metric_accuracy_verified=False):
    """Compact camera observation shared by learned depth and virtual cameras.

    Eight rows by eight columns sample the pixel nearest each image-cell center,
    ordered top-to-bottom then left-to-right, and also record each cell's exact
    nearest finite positive patch minimum (`cellMinValues`, `cellMinValid`,
    `cellMinPixels`) so thin obstacles cannot slip between the 64 center pixels.
    Values are optical-axis Z depths, not ray lengths, body heights or
    traversability. Invalid readings stay null with an explicit mask; no
    interpolation fills holes. K and samplePixels/cellMinPixels reconstruct each
    sampled optical ray. The enclosing camera measurement retains
    frame/epoch/source/receipt-time identity; consumers derive age at use from
    that timestamp, never from repeated reads of the grid.
    """
    import numpy as np
    image = np.asarray(depth, dtype=float)
    k = np.asarray(intrinsics, dtype=float)
    if image.ndim != 2 or not all(image.shape):
        raise ValueError("Spatial depth requires a nonempty image")
    if k.shape != (3, 3) or not np.isfinite(k).all() or k[0, 0] <= 0 or k[1, 1] <= 0:
        raise ValueError("Spatial depth requires finite positive camera intrinsics")
    if camera_to_body is not None:
        camera_to_body = rigid(camera_to_body).tolist()
    height, width = image.shape
    pixels = [(min(width-1, int((col+.5)*width/8)),
               min(height-1, int((row+.5)*height/8)))
              for row in range(8) for col in range(8)]
    samples = [float(image[y, x]) for x, y in pixels]
    valid = [bool(np.isfinite(value) and value > 0) for value in samples]

    masked = np.where(np.isfinite(image) & (image > 0), image, np.inf)
    cell_min_values = []
    cell_min_valid = []
    cell_min_pixels = []
    for row in range(8):
        y0 = min(height - 1, int(row * height / 8))
        y1 = min(height, max(y0 + 1, int((row + 1) * height / 8)))
        for col in range(8):
            x0 = min(width - 1, int(col * width / 8))
            x1 = min(width, max(x0 + 1, int((col + 1) * width / 8)))
            cx, cy = pixels[row * 8 + col]
            patch = masked[y0:y1, x0:x1]
            flat_idx = int(np.argmin(patch))
            local_y, local_x = divmod(flat_idx, patch.shape[1])
            min_val = float(patch[local_y, local_x])
            if math.isfinite(min_val):
                cell_min_values.append(min_val)
                cell_min_valid.append(True)
                cell_min_pixels.append([int(x0 + local_x), int(y0 + local_y)])
            else:
                cell_min_values.append(None)
                cell_min_valid.append(False)
                cell_min_pixels.append([int(cx), int(cy)])

    return dict(schema="ainekio-depth-grid-v1", rows=8, columns=8,
        frame="camera-optical", depthKind="optical-axis-z", units=units,
        values=[value if ok else None for value, ok in zip(samples, valid)], valid=valid,
        cellMinValues=cell_min_values, cellMinValid=cell_min_valid,
        cellMinPixels=cell_min_pixels,
        available=any(valid) or any(cell_min_valid),
        samplePixels=[list(pixel) for pixel in pixels],
        imageSize=[width, height], cameraMatrix=k.tolist(),
        scaleSource=scale_source, intrinsicsSource=intrinsics_source,
        cameraToBody=camera_to_body, extrinsicsSource=extrinsics_source,
        metricAccuracyVerified=bool(metric_accuracy_verified))


def _wrap_angle_rad(angle_rad: float) -> float:
    return math.atan2(math.sin(angle_rad), math.cos(angle_rad))


class EgocentricObstacleRing:
    """Deterministic short-term 12-sector body-frame near-obstacle ring.

    Retains observed near-floor/corridor obstacle points across brief camera FOV
    blind spots by rigidly transforming them with measured body pose deltas,
    clearing free-space rays on re-observation, and pruning stale or distant
    points without fabricating unobserved obstacles.
    """

    SCHEMA = "ainekio-egocentric-ring-v1"
    SECTOR_COUNT = 12
    SECTOR_WIDTH_DEG = 30.0
    _OPTICAL_TO_FORWARD = (
        (0.0, 0.0, 1.0, 0.0),
        (-1.0, 0.0, 0.0, 0.0),
        (0.0, -1.0, 0.0, 0.0),
        (0.0, 0.0, 0.0, 1.0),
    )

    def __init__(
        self,
        *,
        min_range_m: float = 0.08,
        max_observe_range_m: float = 1.00,
        max_range_m: float = 1.25,
        max_age_s: float = 12.0,
        min_z_m: float = -0.08,
        max_z_m: float = 0.35,
        clear_margin_m: float = 0.05,
        merge_radius_m: float = 0.04,
        max_points: int = 192,
    ) -> None:
        if not (math.isfinite(min_range_m) and math.isfinite(max_observe_range_m)
                and math.isfinite(max_range_m) and 0.0 < min_range_m < max_observe_range_m <= max_range_m):
            raise ValueError("EgocentricObstacleRing range bounds must satisfy 0 < min < max_observe <= max")
        if not (math.isfinite(max_age_s) and max_age_s > 0.0):
            raise ValueError("EgocentricObstacleRing max_age_s must be finite and positive")
        if not (math.isfinite(min_z_m) and math.isfinite(max_z_m) and min_z_m < max_z_m):
            raise ValueError("EgocentricObstacleRing z bounds must be finite and ordered")
        self.min_range_m = float(min_range_m)
        self.max_observe_range_m = float(max_observe_range_m)
        self.max_range_m = float(max_range_m)
        self.max_age_s = float(max_age_s)
        self.min_z_m = float(min_z_m)
        self.max_z_m = float(max_z_m)
        self.clear_margin_m = float(clear_margin_m)
        self.merge_radius_m = float(merge_radius_m)
        self.max_points = max(self.SECTOR_COUNT, int(max_points))
        self._points: list[tuple[float, float, float, float]] = []
        self._last_observation_s: float | None = None
        self._fov_center_rad: float = 0.0
        self._fov_half_rad: float = 0.0
        self._has_fov: bool = False

    @staticmethod
    def sector_for_bearing(bearing_deg: float) -> int:
        wrapped = float(bearing_deg) % 360.0
        return int(((wrapped + 15.0) % 360.0) // 30.0) % 12

    @staticmethod
    def sector_center_bearing_deg(sector: int) -> float:
        deg = (int(sector) % 12) * 30.0
        return deg if deg <= 180.0 else deg - 360.0

    def reset(self) -> None:
        self._points.clear()
        self._last_observation_s = None
        self._fov_center_rad = 0.0
        self._fov_half_rad = 0.0
        self._has_fov = False

    def _prune(self, now_s: float) -> None:
        if self._last_observation_s is not None and (now_s - self._last_observation_s) > self.max_age_s:
            self._points.clear()
            return
        self._points = [
            (x, y, z, ts)
            for x, y, z, ts in self._points
            if 0.0 <= (now_s - ts) <= self.max_age_s
            and 1e-4 <= math.hypot(x, y) <= self.max_range_m
        ]

    def advance_pose(
        self,
        dx_body_m: float,
        dy_body_m: float,
        dyaw_rad: float,
        now_s: float,
    ) -> None:
        if not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
            for v in (dx_body_m, dy_body_m, dyaw_rad, now_s)
        ):
            self.reset()
            return
        dx = float(dx_body_m)
        dy = float(dy_body_m)
        dyaw = float(dyaw_rad)
        now = float(now_s)
        if self._last_observation_s is not None and now < self._last_observation_s:
            self.reset()
            return
        cos_a = math.cos(-dyaw)
        sin_a = math.sin(-dyaw)
        transformed: list[tuple[float, float, float, float]] = []
        for x, y, z, ts in self._points:
            age = now - ts
            if age < 0.0 or age > self.max_age_s:
                continue
            rx = x - dx
            ry = y - dy
            nx = cos_a * rx - sin_a * ry
            ny = sin_a * rx + cos_a * ry
            r = math.hypot(nx, ny)
            if math.isfinite(r) and 1e-4 <= r <= self.max_range_m:
                transformed.append((nx, ny, z, ts))
        self._points = transformed
        if self._last_observation_s is not None and (now - self._last_observation_s) > self.max_age_s:
            self._points.clear()

    def observe_spatial_depth(self, spatial_grid, timestamp_s: float) -> bool:
        import numpy as np

        if not (isinstance(timestamp_s, (int, float)) and not isinstance(timestamp_s, bool)
                and math.isfinite(float(timestamp_s))):
            return False
        now = float(timestamp_s)
        if self._last_observation_s is not None and now < self._last_observation_s:
            self.reset()
        self._prune(now)

        if not isinstance(spatial_grid, dict):
            return False
        if (spatial_grid.get("schema") != "ainekio-depth-grid-v1"
                or spatial_grid.get("rows") != 8
                or spatial_grid.get("columns") != 8
                or not spatial_grid.get("available")):
            return False
        image_size = spatial_grid.get("imageSize")
        raw_k = spatial_grid.get("cameraMatrix")
        if (not isinstance(image_size, (list, tuple)) or len(image_size) != 2
                or any(not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0 for v in image_size)):
            return False
        width, height = int(image_size[0]), int(image_size[1])
        try:
            k = np.asarray(raw_k, dtype=float)
        except (TypeError, ValueError):
            return False
        if k.shape != (3, 3) or not np.isfinite(k).all() or k[0, 0] <= 0.0 or k[1, 1] <= 0.0:
            return False

        raw_extrinsics = spatial_grid.get("cameraToBody")
        has_extrinsics = raw_extrinsics is not None
        try:
            transform = rigid(raw_extrinsics) if has_extrinsics else np.asarray(self._OPTICAL_TO_FORWARD, dtype=float)
        except ValueError:
            return False

        rot = transform[:3, :3]
        trans = transform[:3, 3]
        k_inv = np.linalg.inv(k)

        # Compute exact body-frame horizontal camera FOV cone from intrinsics and mount.
        cx_img = float(np.clip(k[0, 2], 0.0, max(0.0, float(width - 1))))
        cy_img = float(np.clip(k[1, 2], 0.0, max(0.0, float(height - 1))))
        left_dir = rot @ (k_inv @ np.array([0.0, cy_img, 1.0], dtype=float))
        right_dir = rot @ (k_inv @ np.array([float(max(0, width - 1)), cy_img, 1.0], dtype=float))
        center_dir = rot @ (k_inv @ np.array([cx_img, cy_img, 1.0], dtype=float))
        center_bearing = math.atan2(float(center_dir[1]), float(center_dir[0]))
        left_delta = abs(_wrap_angle_rad(math.atan2(float(left_dir[1]), float(left_dir[0])) - center_bearing))
        right_delta = abs(_wrap_angle_rad(math.atan2(float(right_dir[1]), float(right_dir[0])) - center_bearing))
        self._fov_center_rad = center_bearing
        self._fov_half_rad = max(left_delta, right_delta)
        self._has_fov = True

        # Select patch-min pooled arrays when available; fall back cleanly to legacy center arrays.
        if (isinstance(spatial_grid.get("cellMinValues"), list)
                and isinstance(spatial_grid.get("cellMinValid"), list)
                and isinstance(spatial_grid.get("cellMinPixels"), list)
                and len(spatial_grid["cellMinValues"]) == 64
                and len(spatial_grid["cellMinValid"]) == 64
                and len(spatial_grid["cellMinPixels"]) == 64):
            min_vals = spatial_grid["cellMinValues"]
            min_valid = spatial_grid["cellMinValid"]
            min_pixels = spatial_grid["cellMinPixels"]
        else:
            min_vals = spatial_grid.get("values") or []
            min_valid = spatial_grid.get("valid") or []
            min_pixels = spatial_grid.get("samplePixels") or []
            if len(min_vals) != 64 or len(min_valid) != 64 or len(min_pixels) != 64:
                return False

        center_vals = spatial_grid.get("values") or []
        center_valid = spatial_grid.get("valid") or []
        center_pixels = spatial_grid.get("samplePixels") or []

        # Step 1: Detect horizontal flat floor plane from lower-half center samples.
        # A flat floor has tightly clustered z_body below the camera axis spanning
        # multiple forward distances (x_span >= 0.025 m) and >= 2 image rows, which
        # cleanly excludes vertical walls and single-row horizontal cords.
        floor_candidates: list[tuple[int, float, float]] = []
        if len(center_vals) == 64 and len(center_valid) == 64 and len(center_pixels) == 64:
            for row in range(4, 8):
                for col in range(8):
                    idx = row * 8 + col
                    if center_valid[idx] is not True:
                        continue
                    z_opt = center_vals[idx]
                    px = center_pixels[idx]
                    if (not isinstance(z_opt, (int, float)) or isinstance(z_opt, bool)
                            or not math.isfinite(float(z_opt)) or float(z_opt) <= 0.0
                            or not isinstance(px, (list, tuple)) or len(px) != 2):
                        continue
                    p_cam = (k_inv @ np.array([float(px[0]), float(px[1]), 1.0], dtype=float)) * float(z_opt)
                    p_body = rot @ p_cam + trans
                    planar = math.hypot(float(p_body[0]), float(p_body[1]))
                    zb = float(p_body[2])
                    if 0.06 <= planar <= 1.50 and -0.20 <= zb <= float(trans[2]) - 0.025:
                        floor_candidates.append((row, float(p_body[0]), zb))

        z_floor: float | None = None
        floor_margin = 0.004
        if len(floor_candidates) >= 6:
            zs = np.array([item[2] for item in floor_candidates], dtype=float)
            z_med = float(np.median(zs))
            inliers = [item for item in floor_candidates if abs(item[2] - z_med) <= 0.012]
            if len(inliers) >= 6:
                inlier_rows = {item[0] for item in inliers}
                inlier_xs = np.array([item[1] for item in inliers], dtype=float)
                inlier_zs = np.array([item[2] for item in inliers], dtype=float)
                if len(inlier_rows) >= 2 and float(np.max(inlier_xs) - np.min(inlier_xs)) >= 0.025:
                    z_floor = float(np.median(inlier_zs))
                    z_mad = float(np.median(np.abs(inlier_zs - z_floor)))
                    floor_margin = min(0.015, max(0.004, 3.0 * 1.4826 * z_mad))

        # Step 2: Project patch-minimum cells into body frame and filter obstacles.
        cell_valid_depth = np.full((8, 8), np.nan, dtype=float)
        cell_is_obstacle = np.zeros((8, 8), dtype=bool)
        new_obstacles: list[tuple[float, float, float, float]] = []
        z_low = self.min_z_m if has_extrinsics else -0.12
        z_high = self.max_z_m

        for row in range(8):
            for col in range(8):
                idx = row * 8 + col
                if min_valid[idx] is not True:
                    continue
                z_opt_raw = min_vals[idx]
                px = min_pixels[idx]
                if (not isinstance(z_opt_raw, (int, float)) or isinstance(z_opt_raw, bool)
                        or not math.isfinite(float(z_opt_raw)) or float(z_opt_raw) <= 0.0
                        or not isinstance(px, (list, tuple)) or len(px) != 2):
                    continue
                z_opt = float(z_opt_raw)
                cell_valid_depth[row, col] = z_opt
                p_cam = (k_inv @ np.array([float(px[0]), float(px[1]), 1.0], dtype=float)) * z_opt
                p_body = rot @ p_cam + trans
                xb, yb, zb = float(p_body[0]), float(p_body[1]), float(p_body[2])
                planar = math.hypot(xb, yb)
                is_flat_floor = (z_floor is not None) and (zb <= z_floor + floor_margin)
                if (self.min_range_m <= planar <= self.max_observe_range_m
                        and z_low <= zb <= z_high
                        and not is_flat_floor):
                    cell_is_obstacle[row, col] = True
                    new_obstacles.append((xb, yb, zb, now))

        # Step 3: Free-space ray clearing for retained points currently inside FOV.
        retained: list[tuple[float, float, float, float]] = []
        for px_b, py_b, pz_b, pts in self._points:
            p_cam = rot.T @ (np.array([px_b, py_b, pz_b], dtype=float) - trans)
            cleared = False
            if float(p_cam[2]) > 0.05:
                uv = k @ (p_cam / float(p_cam[2]))
                uk, vk = float(uv[0]), float(uv[1])
                if 0.0 <= uk < width and 0.0 <= vk < height:
                    col_k = min(7, max(0, int(uk * 8.0 / width)))
                    row_k = min(7, max(0, int(vk * 8.0 / height)))
                    obs_z = float(cell_valid_depth[row_k, col_k])
                    if math.isfinite(obs_z):
                        near_new = any(
                            math.hypot(px_b - nx, py_b - ny) <= self.merge_radius_m
                            for nx, ny, _, _ in new_obstacles
                        )
                        if not near_new:
                            if obs_z > float(p_cam[2]) + self.clear_margin_m:
                                cleared = True
                            elif (not cell_is_obstacle[row_k, col_k]
                                  and z_floor is not None
                                  and pz_b > z_floor + floor_margin):
                                cleared = True
            if not cleared:
                retained.append((px_b, py_b, pz_b, pts))

        # Step 4: Replace stale retained points near fresh observations without
        # letting adjacent cells from the same frame domino-delete across a wall.
        if new_obstacles:
            retained = [
                pt for pt in retained
                if all(
                    math.hypot(nx - pt[0], ny - pt[1]) > self.merge_radius_m
                    for nx, ny, _, _ in new_obstacles
                )
            ]
            deduped_new: list[tuple[float, float, float, float]] = []
            for pt in sorted(new_obstacles, key=lambda p: math.hypot(p[0], p[1])):
                if all(math.hypot(pt[0] - ex[0], pt[1] - ex[1]) > 0.01 for ex in deduped_new):
                    deduped_new.append(pt)
            retained.extend(deduped_new)

        if len(retained) > self.max_points:
            nearest_by_sector: dict[int, tuple[float, float, float, float]] = {}
            for pt in retained:
                sec = self.sector_for_bearing(math.degrees(math.atan2(pt[1], pt[0])))
                prev = nearest_by_sector.get(sec)
                if prev is None or math.hypot(pt[0], pt[1]) < math.hypot(prev[0], prev[1]):
                    nearest_by_sector[sec] = pt
            protected = list(nearest_by_sector.values())
            protected_ids = {id(pt) for pt in protected}
            others = [pt for pt in retained if id(pt) not in protected_ids]
            others.sort(key=lambda pt: (math.hypot(pt[0], pt[1]), -pt[3]))
            retained = protected + others[: max(0, self.max_points - len(protected))]

        self._points = retained
        self._last_observation_s = now
        return True

    def snapshot(self, now_s: float) -> dict:
        now = float(now_s)
        available = (
            self._last_observation_s is not None
            and math.isfinite(now)
            and 0.0 <= (now - self._last_observation_s) <= self.max_age_s
        )
        sector_best: list[tuple[float, float, float] | None] = [None] * self.SECTOR_COUNT
        if available:
            for x, y, _z, ts in self._points:
                age = now - ts
                if age < 0.0 or age > self.max_age_s:
                    continue
                dist = math.hypot(x, y)
                if not math.isfinite(dist) or dist > self.max_range_m:
                    continue
                bearing_rad = math.atan2(y, x)
                sec = self.sector_for_bearing(math.degrees(bearing_rad))
                current = sector_best[sec]
                if current is None or dist < current[0]:
                    sector_best[sec] = (dist, age, bearing_rad)

        min_clearance: float | None = None
        nearest_sector: int | None = None
        nearest_bearing_deg: float | None = None
        sectors: list[dict] = []
        for idx in range(self.SECTOR_COUNT):
            center_deg = self.sector_center_bearing_deg(idx)
            best = sector_best[idx]
            if best is not None:
                dist, age, bearing_rad = best
                in_fov = bool(
                    available
                    and self._has_fov
                    and abs(_wrap_angle_rad(bearing_rad - self._fov_center_rad)) <= self._fov_half_rad + 1e-6
                )
                sectors.append({
                    "sector": idx,
                    "centerBearingDeg": center_deg,
                    "distanceMetres": dist,
                    "ageSeconds": age,
                    "inCurrentFov": in_fov,
                })
                if min_clearance is None or dist < min_clearance:
                    min_clearance = dist
                    nearest_sector = idx
                    nearest_bearing_deg = math.degrees(bearing_rad)
            else:
                center_rad = math.radians(center_deg)
                in_fov = bool(
                    available
                    and self._has_fov
                    and abs(_wrap_angle_rad(center_rad - self._fov_center_rad)) <= self._fov_half_rad + 1e-6
                )
                sectors.append({
                    "sector": idx,
                    "centerBearingDeg": center_deg,
                    "distanceMetres": None,
                    "ageSeconds": None,
                    "inCurrentFov": in_fov,
                })

        return {
            "schema": self.SCHEMA,
            "available": available,
            "sectorCount": self.SECTOR_COUNT,
            "sectorWidthDeg": self.SECTOR_WIDTH_DEG,
            "minClearanceMetres": min_clearance,
            "nearestSector": nearest_sector,
            "nearestBearingDeg": nearest_bearing_deg,
            "sectors": sectors,
        }


def worker_environment():
    env = os.environ.copy()
    visible = env.get("AINEKIO_DEPTH_CUDA_VISIBLE_DEVICES", _LAUNCH_CUDA_VISIBLE_DEVICES)
    if visible is None:
        env.pop("CUDA_VISIBLE_DEVICES", None)
    else:
        env["CUDA_VISIBLE_DEVICES"] = visible
    return env


def settings(value):
    mode = value.get("mode", "ground-plane")
    if mode not in ("ground-plane", "moge-open3d"):
        raise ValueError("Unknown camera motion source")
    level = value.get("resolution_level", 0)
    if type(level) is not int or not 0 <= level <= 9:
        raise ValueError("MoGe resolution level must be 0–9")
    transform = value.get("cameraToBody")
    if transform is not None:
        transform = rigid(transform).tolist()
    return {"mode": mode, "resolution_level": level, "cameraToBody": transform}


class DepthMotion:
    """Called only on the camera metric executor; inference has no deadline.

    Uses a separate interpreter so Torch/model globals do not enter the gateway.
    The selected interpreter must contain OpenCV and the existing ComfyUI MoGe
    runtime. Its paths are host configuration, never supplied by robot traffic.
    """
    def __init__(self, instance):
        self.instance = instance
        self.process_handle = None

    def process(self, robot, epoch, counter, received, jpeg, timestamp, config, attitude=None):
        if self.process_handle is not None and self.process_handle.poll() is not None:
            self.close()
        if self.process_handle is None:
            self.process_handle = subprocess.Popen(
                [os.environ.get("AINEKIO_DEPTH_PYTHON", sys.executable),
                 str(Path(__file__).with_name("depth_motion_worker.py"))],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1,
                env=worker_environment())
        request = dict(robot=robot, epoch=epoch, counter=counter,
                       received=received, timestamp=timestamp, instance=self.instance,
                       jpeg=base64.b64encode(jpeg).decode(), config=config, attitude=attitude)
        proc = self.process_handle
        proc.stdin.write(json.dumps(request, allow_nan=False)+"\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("Depth worker exited before returning a measurement")
        result = json.loads(line)
        if "error" in result:
            raise ValueError(result["error"])
        return result

    def range(self, frame_id, point, source_frame=None):
        if self.process_handle is not None and self.process_handle.poll() is not None:
            self.close()
        if self.process_handle is None:
            return {"available": False, "reason": "Depth worker has no retained camera frame"}
        request = {"range": {"frameId": frame_id, "point": point, "sourceFrame": source_frame, "instance": self.instance}}
        proc = self.process_handle
        proc.stdin.write(json.dumps(request, allow_nan=False)+"\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("Depth worker exited before returning a range measurement")
        result = json.loads(line)
        if "error" in result:
            raise ValueError(result["error"])
        return result

    def reset(self, robot):
        if self.process_handle is not None:
            proc = self.process_handle
            if proc.poll() is not None:
                self.close()
                return
            proc.stdin.write(json.dumps({"reset": robot})+"\n")
            proc.stdin.flush()
            if not proc.stdout.readline():
                raise RuntimeError("Depth worker exited")

    def close(self):
        if self.process_handle is not None:
            proc, self.process_handle = self.process_handle, None
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
            proc.stdout.close()
