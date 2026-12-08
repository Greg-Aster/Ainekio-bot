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
    ordered top-to-bottom then left-to-right. Values are optical-axis Z depths,
    not ray lengths, body heights, nearest obstacles or traversability. Invalid
    readings stay null with an explicit mask; no interpolation fills holes.
    K and samplePixels reconstruct each sampled optical ray. The enclosing
    camera measurement retains frame/epoch/source/receipt-time identity; consumers
    derive age at use from that timestamp, never from repeated reads of the grid.
    """
    import numpy as np
    image = np.asarray(depth)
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
    return dict(schema="ainekio-depth-grid-v1", rows=8, columns=8,
        frame="camera-optical", depthKind="optical-axis-z", units=units,
        values=[value if ok else None for value, ok in zip(samples, valid)], valid=valid,
        available=any(valid), samplePixels=[list(pixel) for pixel in pixels],
        imageSize=[width, height], cameraMatrix=k.tolist(),
        scaleSource=scale_source, intrinsicsSource=intrinsics_source,
        cameraToBody=camera_to_body, extrinsicsSource=extrinsics_source,
        metricAccuracyVerified=bool(metric_accuracy_verified))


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
