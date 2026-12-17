"""MoGe-2 depth + feature-map visual odometry, isolated from the gateway.

Depth is a model estimate, not a calibrated range sensor. This is local
odometry, not loop-closing SLAM. Camera-origin motion is reported unless an
explicit measured camera-to-body transform is supplied.
"""
from __future__ import annotations

import base64
from collections import deque
from contextlib import redirect_stdout
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

import numpy as np

DEFAULT_MIN_FREE_VRAM_MIB = 700.0


def _min_free_vram_mib(env=None) -> float:
    source = os.environ if env is None else env
    raw = source.get("AINEKIO_DEPTH_MIN_FREE_VRAM_MIB")
    if raw is None or not str(raw).strip():
        return DEFAULT_MIN_FREE_VRAM_MIB
    try:
        value = float(raw)
        return value if math.isfinite(value) and value >= 0.0 else DEFAULT_MIN_FREE_VRAM_MIB
    except ValueError:
        return DEFAULT_MIN_FREE_VRAM_MIB


def _query_nvidia_smi_free_mib() -> list[tuple[int, float]]:
    try:
        completed = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if completed.returncode != 0:
        return []
    devices: list[tuple[int, float]] = []
    for line in completed.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 2:
            continue
        try:
            idx = int(parts[0])
            free_mib = float(parts[1])
        except ValueError:
            continue
        if idx >= 0 and math.isfinite(free_mib):
            devices.append((idx, free_mib))
    return devices


def configure_worker_cuda_visibility(
    env=None,
    *,
    gpu_free_mib: list[tuple[int, float]] | None = None,
    min_free_mib: float | None = None,
) -> str:
    """Select the GPU with the most free VRAM before Torch/ComfyUI initializes CUDA.

    Running before importing Torch avoids creating a CUDA primary context on an
    already-full GPU (e.g., GPU 0 hosting llama-server) and falls back cleanly
    to CPU when no visible GPU meets the minimum free-VRAM threshold.
    """
    target_env = os.environ if env is None else env
    forced = str(target_env.get("AINEKIO_DEPTH_DEVICE") or "").strip().lower()
    if forced == "cpu":
        target_env["CUDA_VISIBLE_DEVICES"] = ""
        return "cpu"

    raw_visible = target_env.get("CUDA_VISIBLE_DEVICES")
    if raw_visible is not None and not raw_visible.strip():
        return "cpu"

    devices = _query_nvidia_smi_free_mib() if gpu_free_mib is None else list(gpu_free_mib)
    if not devices:
        return "auto"

    allowed_indices: set[int] | None = None
    if raw_visible is not None:
        parsed_indices: set[int] = set()
        for token in raw_visible.split(","):
            token = token.strip()
            if not token:
                continue
            if token.isdigit():
                parsed_indices.add(int(token))
            else:
                # Non-numeric UUID/MIG token: preserve operator setting verbatim.
                return f"cuda:{raw_visible.strip()}"
        if parsed_indices:
            allowed_indices = parsed_indices

    candidates = [
        (idx, free_mib)
        for idx, free_mib in devices
        if allowed_indices is None or idx in allowed_indices
    ]
    if not candidates:
        target_env["CUDA_VISIBLE_DEVICES"] = ""
        return "cpu"

    threshold = _min_free_vram_mib(target_env) if min_free_mib is None else float(min_free_mib)
    qualifying = [(idx, free_mib) for idx, free_mib in candidates if free_mib >= threshold]
    if qualifying:
        # Best-fit across qualifying GPUs: place the ~655 MiB fp16 MoGe-2 worker on the
        # smallest GPU that comfortably fits it, keeping the largest GPU open for
        # primary LLM weights even if the LLM is currently idle/unloaded.
        best_idx, _ = min(qualifying, key=lambda item: (item[1], -item[0]))
        target_env["CUDA_VISIBLE_DEVICES"] = str(best_idx)
        return f"cuda:{best_idx}"
    target_env["CUDA_VISIBLE_DEVICES"] = ""
    return "cpu"


def _is_cuda_oom(error: BaseException) -> bool:
    name = type(error).__name__.lower()
    if "outofmemory" in name:
        return True
    message = str(error).lower()
    return (
        "cuda out of memory" in message
        or "cuda error: out of memory" in message
        or "cudaerrormemoryallocation" in message
    )

if __package__:
    from .depth_motion import EgocentricObstacleRing, align_source_gray, spatial_depth, track_ground_contact
else:  # Existing worker launches this file in its own interpreter.
    from depth_motion import EgocentricObstacleRing, align_source_gray, spatial_depth, track_ground_contact


OPTICAL_TO_FORWARD = np.array([[0., 0, 1, 0], [-1., 0, 0, 0],
                               [0., -1., 0, 0], [0., 0, 0, 1]])


def body_pose(world_from_camera, camera_to_body=None):
    """Convert the tracked camera pose with the mounting lever arm retained."""
    body_from_camera = (OPTICAL_TO_FORWARD if camera_to_body is None
                        else np.asarray(camera_to_body, dtype=float))
    return body_from_camera @ world_from_camera @ np.linalg.inv(body_from_camera)


def camera_position(world_from_camera, camera_to_body=None):
    """Convert OpenCV camera axes to body convention; preserve the lever arm."""
    relative = body_pose(world_from_camera, camera_to_body)
    return dict(xMetres=float(relative[0, 3]), yMetres=float(relative[1, 3]),
                zMetres=float(relative[2, 3]),
                headingDegrees=math.degrees(math.atan2(relative[1, 0], relative[0, 0])),
                uncertaintyMetres=None)


def pose_motion(previous, current, seconds):
    """Frame-interval motion estimate, not IMU integration or actuator authority."""
    displacement = current[:3, 3] - previous[:3, 3]
    heading = lambda pose: math.atan2(pose[1, 0], pose[0, 0])
    turn = math.atan2(math.sin(heading(current)-heading(previous)),
                      math.cos(heading(current)-heading(previous)))
    return dict(velocity_body_m_s=(current[:3, :3].T @ displacement / seconds).tolist(),
                yaw_rate_rad_s=turn/seconds, turn_rad=turn,
                travelled_m=float(np.linalg.norm(displacement)))


def quaternion_rotation(value):
    w, x, y, z = np.asarray(value, dtype=float)/np.linalg.norm(value)
    return np.array([[1-2*(y*y+z*z), 2*(x*y-z*w), 2*(x*z+y*w)],
                     [2*(x*y+z*w), 1-2*(x*x+z*z), 2*(y*z-x*w)],
                     [2*(x*z-y*w), 2*(y*z+x*w), 1-2*(x*x+y*y)]])


def known_rotation_translation(points, pixels, intrinsics, rotation):
    """Known-rotation absolute pose, using 3-D landmarks (not unit translation).

    Same geometric problem as OpenGV absolute_pose::p2p:
    https://laurentkneip.github.io/opengv/namespaceopengv_1_1absolute__pose.html
    Here two-bearing hypotheses solve [I-bb'] t = -[I-bb'] R X;
    inliers refine translation only. Existing PnPRansac defaults are retained:
    100 hypotheses, 8-pixel residual, at least six supported landmarks.
    """
    import cv2
    rotated = np.asarray(points) @ rotation.T
    rays = np.column_stack([pixels,np.ones(len(pixels))]) @ np.linalg.inv(intrinsics).T
    rays /= np.linalg.norm(rays,axis=1)[:,None]
    projectors = np.eye(3)[None]-rays[:,:,None]*rays[:,None,:]
    rhs = -np.einsum('nij,nj->ni',projectors,rotated)
    def fit(indices):
        a = projectors[indices].reshape(-1,3)
        t, _, rank, _ = np.linalg.lstsq(a,rhs[indices].reshape(-1),rcond=None)
        return t if rank == 3 else None
    def errors(t):
        camera = rotated+t
        projected = camera @ intrinsics.T
        predicted = projected[:,:2]/projected[:,2,None]
        return np.where(camera[:,2] > 0, np.linalg.norm(predicted-pixels,axis=1), np.inf)
    rng = np.random.default_rng(0)
    keep, best_error = np.array([],dtype=int), np.inf
    for _ in range(100):
        t = fit(rng.choice(len(points),2,replace=False))
        if t is None:
            continue
        error = errors(t)
        indices = np.flatnonzero(error < 8.)
        score = float(error[indices].sum())
        if len(indices) > len(keep) or (len(indices) == len(keep) and score < best_error):
            keep, best_error = indices, score
    if len(keep) < 6:
        raise ValueError("Camera known-rotation landmark pose fit failed")
    t = fit(keep)
    if t is None:
        raise ValueError("Camera known-rotation translation is unobservable")
    rvec = cv2.Rodrigues(rotation)[0]
    # Reprojection Gauss-Newton with only the three translation columns.
    for _ in range(20):
        predicted, jacobian = cv2.projectPoints(points[keep],rvec,t,intrinsics,None)
        residual = (predicted.reshape(-1,2)-pixels[keep]).reshape(-1)
        step, _, rank, _ = np.linalg.lstsq(jacobian[:,3:6],-residual,rcond=None)
        if rank < 3:
            raise ValueError("Camera known-rotation translation is unobservable")
        t += step
        if np.linalg.norm(step) < 1e-10:
            break
    error = errors(t)
    keep = np.flatnonzero(error < 8.)
    if len(keep) < 6 or not np.isfinite(t).all():
        raise ValueError("Camera known-rotation landmark refinement failed")
    return t, keep, float(np.sqrt(np.mean(error[keep]**2)))


class FeatureMap:
    """Track fixed 3-D landmarks rather than changes in predicted depth.

    Matched landmarks retain their world positions. Newly visible landmarks
    use model depth aligned to the retained landmarks' scale. This avoids
    interpreting independent per-image depth changes as camera translation.
    The map contains the current image's features, not an ever-growing atlas.
    """
    def __init__(self):
        import cv2
        self.detector = cv2.SIFT_create(nfeatures=2000)
        self.descriptors = None
        self.points = None

    def process(self, rgb, depth, intrinsics, camera_rotation):
        import cv2
        keypoints, descriptors = self.detector.detectAndCompute(
            cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), None)
        if descriptors is None or len(keypoints) < 6:
            raise ValueError("Insufficient image features for camera pose")
        pixels = np.array([p.pt for p in keypoints], np.float64)
        indices = np.rint(pixels).astype(int)
        z = depth[indices[:, 1], indices[:, 0]]
        valid = np.isfinite(z) & (z > 0)
        pixels, descriptors, z = pixels[valid], descriptors[valid], z[valid]
        if len(pixels) < 6:
            raise ValueError("Insufficient depth-supported landmarks for camera pose")
        rays = np.column_stack([pixels, np.ones(len(pixels))]) @ np.linalg.inv(intrinsics).T
        pose = np.eye(4)
        pose[:3,:3] = camera_rotation
        quality = {"matches": 0, "inliers": 0, "reprojectionPixels": None}
        retained = None
        scale = 1.
        if self.descriptors is not None:
            pairs = cv2.BFMatcher().knnMatch(self.descriptors, descriptors, k=2)
            matches = [p[0] for p in pairs if len(p) == 2 and p[0].distance < .75*p[1].distance]
            # Multiple source landmarks cannot all own the same image feature.
            unique = {m.trainIdx: m for m in sorted(matches, key=lambda m: m.distance, reverse=True)}
            matches = list(unique.values())
            if len(matches) < 6:
                raise ValueError("Insufficient matched landmarks for camera pose")
            old = np.array([m.queryIdx for m in matches])
            new = np.array([m.trainIdx for m in matches])
            points, observed = self.points[old], pixels[new]
            rotation = camera_rotation.T
            translation, keep, reprojection = known_rotation_translation(points, observed, intrinsics, rotation)
            camera_from_world = np.eye(4)
            camera_from_world[:3, :3] = rotation
            camera_from_world[:3, 3] = translation
            pose = np.linalg.inv(camera_from_world)
            predicted = points[keep] @ rotation.T + translation
            scale = float(np.median(predicted[:, 2]/z[new[keep]]))
            if not np.isfinite(pose).all() or not math.isfinite(scale) or scale <= 0:
                raise ValueError("Camera landmark fit has invalid depth")
            quality = dict(matches=len(matches), inliers=len(keep), reprojectionPixels=reprojection,
                           rotationSource="capture-aligned-p4-fused-attitude")
            retained = (new[keep], points[keep])
        world = (rays*(z*scale)[:, None]) @ pose[:3, :3].T + pose[:3, 3]
        if retained is not None:
            world[retained[0]] = retained[1]
        self.points, self.descriptors = world, descriptors
        return pose, quality


class Estimator:
    def __init__(self):
        self.device_label = configure_worker_cuda_visibility()
        import torch
        from safetensors.torch import load_file
        root = Path(os.environ.get("AINEKIO_DEPTH_COMFY_ROOT", Path.home()/"ComfyUI"))
        sys.path.insert(0, str(root))
        if self.device_label == "cpu":
            import comfy.cli_args
            comfy.cli_args.args.cpu = True
        from comfy.ldm.moge.model import MoGeModel
        path = Path(os.environ.get("AINEKIO_DEPTH_MODEL",
                    root/"models/geometry_estimation/moge_2_vitl_normal_fp16.safetensors"))
        self.model_id = hashlib.sha256(path.read_bytes()).hexdigest()
        self.model = MoGeModel(load_file(str(path)))
        if self.model.version != "v2":
            raise ValueError("Metric camera motion requires MoGe-2 metric-scale weights")
        self.torch = torch
        self.device = torch.device("cpu") if self.device_label == "cpu" else self.model.load_device
        if self.device.type == "cpu":
            self._configure_cpu_model()
        print(f"[depth-motion] MoGe-2 initialized on {self.device_label} (torch={self.device})", file=sys.stderr, flush=True)
        self.states = {}
        self.optics = {}
        self.frames = {}
        self.frame_history = {}
        self.frame_poses = {}
        self.contacts = {}
        self.obstacle_rings = {}

    def _configure_cpu_model(self):
        torch = self.torch
        cpu = torch.device("cpu")
        self.device = cpu
        self.device_label = "cpu"
        self.model.load_device = cpu
        self.model.dtype = torch.float32
        if hasattr(self.model, "patcher") and self.model.patcher is not None:
            self.model.patcher.load_device = cpu
            self.model.patcher.offload_device = cpu
        self.model.model.to(device=cpu, dtype=torch.float32)

    def _fallback_to_cpu(self, error: BaseException):
        torch = self.torch
        print(f"[depth-motion] MoGe-2 CUDA OOM on {self.device_label} ({error}); falling back to cpu", file=sys.stderr, flush=True)
        try:
            import comfy.model_management
            comfy.model_management.unload_all_models()
        except Exception:
            pass
        try:
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
        self._configure_cpu_model()

    def reset(self, robot):
        self.states.pop(robot, None)
        if hasattr(self, "frames"):
            self.frames.pop(robot, None)
        if hasattr(self, "frame_history"):
            self.frame_history.pop(robot, None)
        if hasattr(self, "frame_poses"):
            self.frame_poses.pop(robot, None)
        if hasattr(self, "obstacle_rings"):
            entry = self.obstacle_rings.pop(robot, None)
            if isinstance(entry, dict) and entry.get("ring") is not None:
                entry["ring"].reset()
        if hasattr(self, "contacts"):
            self.contacts = {k: v for k, v in self.contacts.items() if v.get("robotId") != robot}

    def _run_depth_pass(self, rgb, level, intrinsics):
        import comfy.model_management
        from comfy.ldm.moge.geometry import recover_focal_shift, intrinsics_from_focal_center
        torch = self.torch
        model = self.model
        device = getattr(self, "device", model.load_device)
        if device.type == "cuda":
            comfy.model_management.load_model_gpu(model.patcher)
            target_device = model.load_device
        else:
            target_device = torch.device("cpu")
        image = torch.from_numpy(rgb.copy()).permute(2, 0, 1)[None].float().to(target_device)/255
        h, w = rgb.shape[:2]
        aspect = w/h
        lo, hi = model.num_tokens_range
        with torch.inference_mode():
            raw = model.model.forward(image, num_tokens=int(lo+(level/9)*(hi-lo)))
            points = raw["points"].float()
            mask = raw["mask"] > model.mask_threshold
            focal = None if intrinsics is None else torch.tensor(
                [2*intrinsics[0, 0]/w*aspect/math.sqrt(1+aspect**2)],
                device=points.device, dtype=points.dtype)
            focal, shift = recover_focal_shift(points, mask, focal=focal)
            if not bool((torch.isfinite(focal) & (focal > 0)).all()):
                raise ValueError("MoGe focal estimation failed")
            half = torch.tensor(.5, device=points.device, dtype=points.dtype)
            diag = focal/2*math.sqrt(1+aspect**2)
            k = intrinsics_from_focal_center(diag/aspect, diag, half, half)[0].cpu().numpy()
            k[0] *= w
            k[1] *= h
            depth = (points[..., 2]+shift[:, None, None])*raw["metric_scale"][:, None, None]
            depth = depth[0].cpu().numpy()
            mask = mask[0].cpu().numpy() & np.isfinite(depth) & (depth > 0)
        if not mask.any():
            raise ValueError("MoGe produced no finite positive depth")
        return np.where(mask, depth, 0).astype(np.float32), k

    def depth(self, rgb, level, intrinsics):
        """Use the installed network and geometry solver, with fixed optics.

        The ComfyUI convenience infer() has a silent 60-degree FOV fallback.
        Here failed focal fitting is reported instead. No fabricated optics.
        """
        device = getattr(self, "device", self.model.load_device)
        try:
            return self._run_depth_pass(rgb, level, intrinsics)
        except RuntimeError as error:
            if device.type == "cuda" and _is_cuda_oom(error):
                self._fallback_to_cpu(error)
                return self._run_depth_pass(rgb, level, intrinsics)
            raise

    def process(self, request):
        import cv2
        started = time.perf_counter()
        rgb = cv2.imdecode(np.frombuffer(base64.b64decode(request["jpeg"]), np.uint8), cv2.IMREAD_COLOR)
        if rgb is None:
            raise ValueError("Invalid camera JPEG")
        rgb = cv2.cvtColor(rgb, cv2.COLOR_BGR2RGB)
        config = request["config"]
        robot = request["robot"]
        key = (request["instance"], request["epoch"], rgb.shape[:2],
               json.dumps(config, sort_keys=True))
        optics_key = (request["instance"], rgb.shape[:2], json.dumps(config, sort_keys=True))
        cached_optics = self.optics.get((robot, optics_key))
        state = self.states.get(robot)
        if state is None or state["key"] != key:
            # A high-resolution still temporarily replaces preview frames.
            # Keep each mode's optics so returning to preview does not invent
            # a new calibration and discard its accumulated gait evidence.
            optics = cached_optics or {"intrinsics": None}
            state = dict(key=key, reference=uuid4().hex, pose=np.eye(4),
                         tracker=FeatureMap(), optics_key=optics_key, **optics)
            self.states[robot] = state
        depth, intrinsics = self.depth(rgb, config["resolution_level"], state["intrinsics"])
        if state["intrinsics"] is None:
            state["intrinsics"] = intrinsics
            state["calibration_id"] = hashlib.sha256(json.dumps(
                ["imu-known-rotation-landmark-odometry-v2", self.model_id, config, intrinsics.tolist()], sort_keys=True).encode()).hexdigest()
            self.optics[(robot, optics_key)] = {k: state[k] for k in ("intrinsics", "calibration_id")}
        quality = {"matches": 0, "inliers": 0, "reprojectionPixels": None}
        tracking_error = None
        attitude = request.get("attitude") or {}
        camera_rotation = None
        stamp = attitude.get("frame_completed_us")
        try:
            if not attitude.get("available"):
                raise ValueError(attitude.get("reason", "Camera frame has no capture-aligned IMU attitude"))
            if config.get("cameraToBody") is None:
                raise ValueError("Camera-to-body transform is required for IMU-constrained pose")
            current_rotation = quaternion_rotation(attitude["orientation_wxyz"])
            if state.get("attitude_boot") != attitude["boot_id"]:
                state.update(attitude_boot=attitude["boot_id"], attitude_reference=current_rotation,
                             tracker=FeatureMap(), reference=uuid4().hex, pose=np.eye(4), motion_sample=None)
            reference = state.setdefault("attitude_reference", current_rotation)
            mounting = np.asarray(config["cameraToBody"])[:3,:3]
            camera_rotation = mounting.T @ reference.T @ current_rotation @ mounting
            state["pose"], quality = state["tracker"].process(rgb, depth, state["intrinsics"], camera_rotation)
        except (RuntimeError, ValueError, cv2.error) as error:
            # Approved recovery: the missing interval is unknown. Establish the
            # next local map with this image if it contains usable features.
            tracking_error = str(error)
            state["reference"] = uuid4().hex
            state["pose"] = np.eye(4)
            state["tracker"] = FeatureMap()
            state.pop("attitude_reference", None)
            if camera_rotation is not None:
                state["attitude_reference"] = current_rotation
                try:
                    state["tracker"].process(rgb, depth, state["intrinsics"], np.eye(3))
                except (RuntimeError, ValueError, cv2.error):
                    pass
        motion = None
        pose = None
        previous = None
        if tracking_error is None:
            pose = body_pose(state["pose"], config.get("cameraToBody"))
            previous = state.get("motion_sample")
            if (previous is not None and previous[0] == state["reference"] and
                    stamp > previous[1]):
                motion = pose_motion(previous[2], pose, (stamp-previous[1])/1e6)
                state["path_m"] += motion["travelled_m"]
                state["heading_rad"] += motion["turn_rad"]
            else:
                state["path_m"], state["heading_rad"] = 0., 0.
            state["motion_sample"] = (state["reference"], stamp, pose.copy())
        else:
            state["motion_sample"] = None
            state["path_m"], state["heading_rad"] = 0., 0.
        frame_id = f"ainekio-camera-{request['instance']}-{robot}-{request['epoch']}-{request['counter']}"
        frames = self.__dict__.setdefault("frames", {})
        frame_history = self.__dict__.setdefault("frame_history", {})
        frame_poses = self.__dict__.setdefault("frame_poses", {})
        contacts = self.__dict__.setdefault("contacts", {})
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        identity = dict(
            robotId=robot, epoch=request["epoch"], gatewayInstance=request["instance"],
            frameCounter=request["counter"], frameId=frame_id,
            frameTimestamp=request["timestamp"], observedAt=request["timestamp"],
            receivedAtMonotonic=request["received"], clock="gateway-receipt",
            referenceId=state["reference"], calibrationId="estimated-"+state["calibration_id"])
        previous_frame = frames.get(robot)
        previous_pose_entry = frame_poses.get(robot)
        if previous_frame is not None and previous_frame[4].get("epoch") != request["epoch"]:
            frame_history.pop(robot, None)
            previous_pose_entry = None
        if previous_frame is not None:
            old_gray, old_depth, old_intrinsics, _, old_identity = previous_frame
            for contact in contacts.values():
                if contact["robotId"] != robot or not contact.get("available"):
                    continue
                if contact["currentFrameId"] != old_identity["frameId"] or old_identity["epoch"] != request["epoch"]:
                    contact.update(available=False, reason="Ground contact frame continuity lost")
                    continue
                old_track_gray = align_source_gray(old_gray, gray)
                if old_track_gray is None:
                    contact.update(available=False, reason="Ground contact frame continuity lost")
                    continue
                old_cx, old_cy = float(contact["pixel"][0]), float(contact["pixel"][1])
                cx, cy = old_cx, old_cy
                if old_gray.shape != gray.shape:
                    cx = cx * (gray.shape[1] / old_gray.shape[1])
                    cy = cy * (gray.shape[0] / old_gray.shape[0])
                h_img, w_img = gray.shape[:2]
                tracked_px = track_ground_contact(old_track_gray, gray, (cx, cy), allow_global=False)
                if tracked_px is None and tracking_error is None and previous_pose_entry is not None:
                    prev_ref, prev_pose = previous_pose_entry
                    if prev_ref == state["reference"] and old_depth is not None and old_intrinsics is not None:
                        old_h, old_w = old_depth.shape[:2]
                        ix = min(max(int(round(old_cx)), 0), old_w - 1)
                        iy = min(max(int(round(old_cy)), 0), old_h - 1)
                        z = float(old_depth[iy, ix])
                        if math.isfinite(z) and z > 0.0:
                            ray = np.linalg.inv(old_intrinsics) @ np.array([old_cx, old_cy, 1.0], dtype=float)
                            world_pt = prev_pose[:3, :3] @ (ray * z) + prev_pose[:3, 3]
                            cam_pt = state["pose"][:3, :3].T @ (world_pt - state["pose"][:3, 3])
                            if math.isfinite(float(cam_pt[2])) and float(cam_pt[2]) > 1e-4:
                                proj = state["intrinsics"] @ cam_pt
                                px_proj = float(proj[0] / proj[2])
                                py_proj = float(proj[1] / proj[2])
                                if math.isfinite(px_proj) and math.isfinite(py_proj):
                                    tracked_px = (px_proj, py_proj)
                if tracked_px is None:
                    tracked_px = track_ground_contact(old_track_gray, gray, (cx, cy), allow_global=True)
                if tracked_px is None:
                    contact.update(available=False, reason="Selected ground contact optical tracking lost")
                elif not (0.0 <= tracked_px[0] < w_img and 0.0 <= tracked_px[1] < h_img):
                    contact.update(available=False, reason="Selected ground contact left the image")
                else:
                    contact.update(pixel=[tracked_px[0], tracked_px[1]], currentFrameId=frame_id)
        entry = (gray, depth, state["intrinsics"].copy(), config.get("cameraToBody"), identity)
        frames[robot] = entry
        frame_poses[robot] = (state["reference"], state["pose"].copy()) if tracking_error is None else None
        history = frame_history.get(robot)
        if history is None:
            history = deque(maxlen=16)
            frame_history[robot] = history
        history.append((gray, identity))
        good = depth[depth > 0]
        lo, hi = np.quantile(good, [.02, .98])
        normalized = np.clip((depth-lo)/max(float(hi-lo), np.finfo(float).eps), 0, 1)
        preview = cv2.applyColorMap((normalized*255).astype(np.uint8), cv2.COLORMAP_TURBO)
        preview[depth == 0] = 0
        preview = cv2.resize(preview, (320, round(320*rgb.shape[0]/rgb.shape[1])))
        png = cv2.imencode(".png", preview)[1].tobytes()
        depth_spatial = spatial_depth(depth, state["intrinsics"],
            units="estimated-metres", scale_source="learned-metric-estimate",
            intrinsics_source="model-estimated-per-image-mode",
            camera_to_body=config.get("cameraToBody"),
            extrinsics_source="configured-transform" if config.get("cameraToBody") else "unavailable",
            metric_accuracy_verified=False)
        obstacle_rings = self.__dict__.setdefault("obstacle_rings", {})
        ring_state = obstacle_rings.get(robot)
        if ring_state is None:
            ring_state = {"ring": EgocentricObstacleRing(), "epoch": request["epoch"], "reference": None}
            obstacle_rings[robot] = ring_state
        ring = ring_state["ring"]
        now_s = float(request["received"])
        if ring_state["epoch"] != request["epoch"]:
            ring.reset()
            ring_state["epoch"] = request["epoch"]
            ring_state["reference"] = None
        if tracking_error is None and config.get("cameraToBody") is not None and pose is not None:
            if (ring_state["reference"] == state["reference"]
                    and previous is not None and previous[0] == state["reference"]):
                delta_pose = np.linalg.inv(previous[2]) @ pose
                ring.advance_pose(
                    float(delta_pose[0, 3]),
                    float(delta_pose[1, 3]),
                    float(math.atan2(delta_pose[1, 0], delta_pose[0, 0])),
                    now_s,
                )
            elif ring_state["reference"] is not None:
                ring.reset()
            ring_state["reference"] = state["reference"]
        else:
            ring.reset()
            ring_state["reference"] = None
        ring.observe_spatial_depth(depth_spatial, now_s)
        egocentric_ring = ring.snapshot(now_s)
        return dict(
            available=tracking_error is None, source="moge2-imu-landmark-odometry", scaleSource="learned-metric-estimate",
            reason="Camera tracking lost; new local reference established" if tracking_error else None,
            trackingError=tracking_error,
            metricAccuracyVerified=False, uncertainty={"metricMetres": None, **quality},
            coordinateOrigin="body" if config.get("cameraToBody") else "camera",
            mounting="configured-transform" if config.get("cameraToBody") else "assumed-forward-upright",
            robotId=robot, epoch=request["epoch"], gatewayInstance=request["instance"],
            frameCounter=request["counter"], frameId=frame_id, frameTimestamp=request["timestamp"],
            observedAt=request["timestamp"], receivedAtMonotonic=request["received"],
            clock="gateway-receipt", attitude=attitude,
            motionClock="device-csi-transfer-completion", exposureAlignmentVerified=False,
            referenceId=state["reference"], calibrationId="estimated-"+state["calibration_id"],
            modelId=self.model_id, referenceKind="local-odometry-no-loop-closure",
            position=camera_position(state["pose"], config.get("cameraToBody")) if tracking_error is None else None,
            velocity_body_m_s=(motion["velocity_body_m_s"]
                if motion is not None and config.get("cameraToBody") else None),
            yaw_rate_rad_s=motion["yaw_rate_rad_s"] if motion is not None else None,
            path_length_m=state["path_m"] if tracking_error is None else None,
            heading_change_rad=state["heading_rad"] if tracking_error is None else None,
            motionIntervalS=((stamp-previous[1])/1e6 if motion is not None else None),
            distanceDefinition="Accumulated 3D odometry displacement within this local reference; estimated metric scale",
            intrinsics=state["intrinsics"].tolist(),
            depth=dict(units="estimated-metres", near=float(lo), far=float(hi),
                       median=float(np.median(good)), validFraction=float((depth > 0).mean())),
            depthSpatial=depth_spatial,
            egocentricObstacleRing=egocentric_ring,
            depthPreview="data:image/png;base64,"+base64.b64encode(png).decode(),
            inferenceMs=(time.perf_counter()-started)*1000)

    def _range_current(self, frame_id, point):
        frames = self.__dict__.setdefault("frames", {})
        for robot, (gray, depth, intrinsics, camera_to_body, identity) in frames.items():
            if identity["frameId"] != frame_id:
                continue
            xy = np.asarray([point.get("x"), point.get("y")], dtype=float)
            if xy.shape != (2,) or not np.isfinite(xy).all() or np.any(xy < 0) or np.any(xy > 1):
                raise ValueError("groundContact must be normalized")
            h, w = depth.shape
            px, py = float(xy[0] * w), float(xy[1] * h)
            ix = min(max(int(round(px)), 0), w - 1)
            iy = min(max(int(round(py)), 0), h - 1)
            z = float(depth[iy, ix])
            if not math.isfinite(z) or z <= 0:
                return {"available": False, "reason": "Selected contact has no valid depth sample"}
            ray = np.linalg.inv(intrinsics) @ np.array([px, py, 1.0])
            body_from_camera = (OPTICAL_TO_FORWARD if camera_to_body is None
                                else np.asarray(camera_to_body, dtype=float))
            body = body_from_camera @ np.r_[ray * z, 1.0]
            return {
                **identity, "available": True,
                "source": "selected-ground-contact-moge2-depth",
                "scaleSource": "learned-metric-estimate",
                "metricAccuracyVerified": False,
                "coordinateOrigin": "body" if camera_to_body is not None else "camera",
                "groundContact": point, "point": point,
                "horizontalOffset": float(0.5 - xy[0]),
                "bearingDegrees": float(math.degrees(math.atan2(body[1], body[0]))),
                "rangeMetres": float(np.linalg.norm(body[:2])),
                "uncertaintyMetres": None,
            }
        return {"available": False, "reason": "Selected contact source frame is no longer retained"}

    @staticmethod
    def _align_source_gray(old_gray, target_gray):
        return align_source_gray(old_gray, target_gray)

    def range(self, request):
        import cv2
        frames = self.__dict__.setdefault("frames", {})
        frame_history = self.__dict__.setdefault("frame_history", {})
        contacts = self.__dict__.setdefault("contacts", {})
        frame_id = request.get("frameId")
        point = request.get("point") or {}
        source_frame = request.get("sourceFrame")
        gateway_instance = request.get("instance")
        xy = np.asarray([point.get("x"), point.get("y")], dtype=float)
        if xy.shape != (2,) or not np.isfinite(xy).all() or np.any(xy < 0) or np.any(xy > 1):
            raise ValueError("groundContact must be normalized")
        if source_frame is not None and source_frame.get("frameId") != frame_id:
            raise ValueError("Retained source identity differs from selected frame")
        key = (frame_id, float(xy[0]), float(xy[1]))
        if key not in contacts:
            for robot, (gray, _, _, _, identity) in frames.items():
                if identity["frameId"] == frame_id:
                    if source_frame is not None and (
                            source_frame.get("robotId") != robot or
                            source_frame.get("epoch") != identity["epoch"] or
                            (gateway_instance is not None and source_frame.get("gatewayInstance") != gateway_instance)):
                        return {"available": False, "reason": "Retained source identity differs from current body camera"}
                    contacts[key] = {
                        "robotId": robot, "available": True, "currentFrameId": frame_id,
                        "referenceFrameTimestamp": source_frame.get("frameTimestamp") if source_frame else identity.get("frameTimestamp"),
                        "pixel": (xy * [gray.shape[1], gray.shape[0]]).tolist(),
                    }
                    break
        if key not in contacts:
            for robot, history in frame_history.items():
                current = frames.get(robot)
                if current is None:
                    continue
                gray, _, _, _, identity = current
                matched = next((entry for entry in reversed(history) if entry[1]["frameId"] == frame_id), None)
                if matched is None:
                    continue
                hist_gray, hist_id = matched
                if hist_id["epoch"] != identity["epoch"]:
                    return {"available": False, "reason": "Selected source belongs to a different body epoch"}
                if source_frame is not None and (
                        source_frame.get("robotId") != robot or
                        source_frame.get("epoch") != identity["epoch"] or
                        (gateway_instance is not None and source_frame.get("gatewayInstance") != gateway_instance)):
                    return {"available": False, "reason": "Retained source identity differs from current body camera"}
                aligned = self._align_source_gray(hist_gray, gray)
                if aligned is None:
                    return {"available": False, "reason": "Selected source image geometry unavailable or changed"}
                source_pixel = (float(xy[0] * gray.shape[1]), float(xy[1] * gray.shape[0]))
                tracked = track_ground_contact(aligned, gray, source_pixel)
                if tracked is None:
                    return {"available": False, "reason": "Selected source-to-current optical correspondence lost"}
                contacts[key] = {
                    "robotId": robot, "available": True,
                    "currentFrameId": identity["frameId"], "pixel": [tracked[0], tracked[1]],
                    "referenceFrameTimestamp": source_frame.get("frameTimestamp") if source_frame else hist_id.get("frameTimestamp"),
                }
                break
        if key not in contacts and source_frame is not None:
            robot = source_frame.get("robotId")
            current = frames.get(robot)
            if current is not None:
                gray, _, _, _, identity = current
                if source_frame.get("epoch") != identity["epoch"] or (
                        gateway_instance is not None and source_frame.get("gatewayInstance") != gateway_instance):
                    return {"available": False, "reason": "Selected source belongs to a different body epoch"}
                jpeg = base64.b64decode(source_frame["jpeg"], validate=True)
                old_gray = self._align_source_gray(cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_GRAYSCALE), gray)
                if old_gray is None:
                    return {"available": False, "reason": "Selected source image geometry unavailable or changed"}
                source_pixel = (float(xy[0] * gray.shape[1]), float(xy[1] * gray.shape[0]))
                tracked = track_ground_contact(old_gray, gray, source_pixel)
                if tracked is None:
                    return {"available": False, "reason": "Selected source-to-current optical correspondence lost"}
                contacts[key] = {
                    "robotId": robot, "available": True,
                    "currentFrameId": identity["frameId"], "pixel": [tracked[0], tracked[1]],
                    "referenceFrameTimestamp": source_frame.get("frameTimestamp"),
                }
        contact = contacts.get(key)
        if not contact:
            return {"available": False, "reason": "Exact ground-contact source frame is not retained"}
        if not contact["available"]:
            return {**contact, "referenceFrameId": frame_id, "referencePoint": point}
        gray, _, _, _, _ = frames[contact["robotId"]]
        current = np.array(contact["pixel"]) / [gray.shape[1], gray.shape[0]]
        if np.any(current < 0) or np.any(current > 1):
            contact.update(available=False, reason="Selected ground contact left the image")
            return {**contact, "referenceFrameId": frame_id, "referencePoint": point}
        result = self._range_current(contact["currentFrameId"], {"x": float(current[0]), "y": float(current[1])})
        return {
            **result, "referenceFrameId": frame_id, "referencePoint": point,
            "referenceFrameTimestamp": contact.get("referenceFrameTimestamp"),
            "contactSource": "explicit-selected-ground-contact", "trackingSource": "optical-flow",
        }


def main():
    estimator = None
    # Libraries can print to stdout during loading. Reserve stdout for JSON.
    for line in sys.stdin:
        try:
            with redirect_stdout(sys.stderr):
                request = json.loads(line)
                if "reset" in request:
                    if estimator is not None:
                        estimator.reset(request["reset"])
                    result = {"reset": True}
                elif "range" in request:
                    if estimator is None:
                        result = {"available": False, "reason": "Depth worker has no retained camera frame"}
                    else:
                        result = estimator.range(request["range"])
                else:
                    if estimator is None:
                        estimator = Estimator()
                    result = estimator.process(request)
            print(json.dumps(result, allow_nan=False), flush=True)
        except Exception as error:
            print(json.dumps({"error": str(error)}), flush=True)


if __name__ == "__main__":
    main()
