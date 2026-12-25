"""Closed-loop executor for the Neural Pose & Emote Controller.

When the connected body advertises `neural_pose_v1`, dispatches compact
single-frame `pose_program` packets (`pose`, C1 cubic Hermite `spline`, `osc`,
`hold`) for local 50 Hz on-chip `int8` PIE execution on the ESP32-P4 without
loading ONNX Runtime on Body Control. Falls back to 50 Hz host `walk_target`
streaming (`walk_nominal_v1`) only on legacy unflashed connections.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
import copy
import math
import os
from pathlib import Path
from uuid import uuid4
import numpy as np
try:
    import torch
except ModuleNotFoundError:
    torch = None  # type: ignore[assignment]

from .actor import NeuralPoseActor
from .contract import JOINTS, PoseObservationHistory, assemble_pose_features
from .goals import (
    STAND_ANGLES_DEG,
    PoseManifold,
    compile_goal_segments,
    sample_goal_segment_at,
    usable_joint_angles_deg,
)

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ACTIVE_POLICY = ROOT / "experiments/freestyle/artifacts/neural-pose-active/policy.onnx"
POSE_PROGRAM_MAX_SEGMENTS = 8
POSE_PROGRAM_MAX_KNOTS = 20


def resolve_active_policy_path() -> Path | None:
    override = os.environ.get("AINEKIO_NEURAL_POSE_POLICY")
    if override is not None:
        if override.strip().lower() in ("", "0", "none", "off", "false"):
            return None
        candidate = Path(override)
        return candidate if candidate.exists() else None
    return DEFAULT_ACTIVE_POLICY if DEFAULT_ACTIVE_POLICY.exists() else None


class NeuralPoseRuntime:
    """Lazy-cached ONNX policy + closed-chain manifold with automatic hot-reload on mtime change."""

    def __init__(self):
        self._cached_key: tuple[str, int] | None = None
        self._actor: NeuralPoseActor | None = None
        self._manifold: PoseManifold | None = None
        self._manifold_env_key: tuple[str, int] | None = None

    def manifold(self) -> PoseManifold:
        """Return cached closed-chain PoseManifold without loading ONNX Runtime."""
        if self._manifold is not None and self._actor is not None:
            return self._manifold
        policy_path = resolve_active_policy_path()
        env_json = (policy_path.resolve().parent / "environment.json") if policy_path is not None else None
        if env_json is not None and env_json.exists():
            key = (str(env_json), int(env_json.stat().st_mtime_ns))
            if self._manifold is None or self._manifold_env_key != key:
                self._manifold = PoseManifold(env_json)
                self._manifold_env_key = key
        elif self._manifold is None:
            self._manifold = PoseManifold()
            self._manifold_env_key = None
        return self._manifold

    def load(self) -> tuple[NeuralPoseActor, PoseManifold] | None:
        policy_path = resolve_active_policy_path()
        if policy_path is None:
            return None
        resolved = policy_path.resolve()
        stat = resolved.stat()
        key = (str(resolved), int(stat.st_mtime_ns))
        if self._cached_key != key or self._actor is None or self._manifold is None:
            try:
                actor = NeuralPoseActor(resolved)
                env_json = resolved.parent / "environment.json"
                manifold = PoseManifold(env_json) if env_json.exists() else PoseManifold()
            except ImportError:
                return None
            self._actor = actor
            self._manifold = manifold
            self._manifold_env_key = (
                (str(env_json), int(env_json.stat().st_mtime_ns)) if env_json.exists() else None
            )
            self._cached_key = key
        return self._actor, self._manifold


def _clamp_int(val: float, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(round(float(val)))))


def support_mask_from_list(support: list[float] | tuple[float, ...] | np.ndarray) -> int:
    """Encode 4-leg `[RL, RR, FL, FR]` support array into a 4-bit mask (`1..15`)."""
    mask = 0
    for leg_idx in range(min(4, len(support))):
        if float(support[leg_idx]) >= 0.5:
            mask |= 1 << leg_idx
    return mask if 1 <= mask <= 15 else 15


def reconstruct_wire_spline_deg(spline_seg: dict, sample_t_ms: np.ndarray) -> np.ndarray:
    """Evaluate a `pose_program` C1 Hermite `spline` wire segment identically to `neural_pose.c`."""
    t_knots = np.asarray(spline_seg["t_ms"], dtype=np.float64)
    k_cnt = len(t_knots)
    q_knots = np.asarray(spline_seg["q_cd"], dtype=np.float64).reshape(k_cnt, 12) * 0.01
    m_knots = np.asarray(spline_seg["m_dps_x10"], dtype=np.float64).reshape(k_cnt, 12) * 0.1

    t_q = np.asarray(sample_t_ms, dtype=np.float64)
    iv = np.clip(np.searchsorted(t_knots, t_q, side="right") - 1, 0, k_cnt - 2)
    t0 = t_knots[iv]
    t1 = t_knots[iv + 1]
    dt_ms = np.maximum(1.0, t1 - t0)
    dt_s = (dt_ms * 0.001)[:, None]
    u = np.clip((t_q - t0) / dt_ms, 0.0, 1.0)[:, None]
    u2 = u * u
    u3 = u2 * u
    h00 = 2.0 * u3 - 3.0 * u2 + 1.0
    h10 = u3 - 2.0 * u2 + u
    h01 = -2.0 * u3 + 3.0 * u2
    h11 = u3 - u2
    out = h00 * q_knots[iv] + h10 * dt_s * m_knots[iv] + h01 * q_knots[iv + 1] + h11 * dt_s * m_knots[iv + 1]
    out[t_q <= t_knots[0]] = q_knots[0]
    out[t_q >= t_knots[-1]] = q_knots[-1]
    return out


def fit_c1_hermite_knots(
    frames_deg: np.ndarray | list[list[float]],
    frames_support: np.ndarray | list[list[float]],
    duration_s: float,
    *,
    settle_end: bool = True,
    is_stand: bool = False,
    speed_scale: float = 0.7,
    max_knots: int = 16,
    tol_deg: float = 0.10,
    start_slope_deg_s: np.ndarray | None = None,
    end_slope_deg_s: np.ndarray | None = None,
) -> tuple[dict[str, object], float]:
    """Fit a Fritsch-Carlson monotone C1 cubic Hermite `spline` wire segment (`<= max_knots`)."""
    max_knots = max(2, min(POSE_PROGRAM_MAX_KNOTS, int(max_knots)))
    dur_ms = _clamp_int(float(duration_s) * 1000.0, 20, 30000)
    spd = _clamp_int(float(speed_scale) * 100.0, 10, 100)

    raw_frames = np.asarray(frames_deg, dtype=np.float64)
    if raw_frames.ndim != 2 or raw_frames.shape[1] != 12:
        raise ValueError("frames_deg must have shape (N, 12)")
    raw_sup = np.asarray(frames_support, dtype=np.float64)
    if len(raw_frames) < 2:
        raw_frames = np.vstack([raw_frames[0], raw_frames[0]])
        raw_sup = np.vstack([raw_sup[0], raw_sup[0]])

    n_raw = len(raw_frames)
    raw_t_ms = np.rint(np.linspace(0.0, float(dur_ms), n_raw)).astype(np.int64)
    raw_t_ms[0] = 0
    raw_t_ms[-1] = dur_ms

    # Ensure unique strictly increasing integer millisecond frame candidates
    keep_idx = [0]
    for i in range(1, n_raw - 1):
        if raw_t_ms[i] > raw_t_ms[keep_idx[-1]] and raw_t_ms[i] < dur_ms:
            keep_idx.append(i)
    keep_idx.append(n_raw - 1)

    frames = raw_frames[keep_idx]
    sup_masks = [support_mask_from_list(raw_sup[i]) for i in keep_idx]
    frame_t_ms = raw_t_ms[keep_idx]
    t_s = frame_t_ms.astype(np.float64) * 0.001
    m_cnt = len(frames)

    vel_dense = np.zeros((m_cnt, 12), dtype=np.float64)
    vel_dense[0] = (
        np.asarray(start_slope_deg_s, dtype=np.float64)
        if start_slope_deg_s is not None
        else (frames[1] - frames[0]) / max(1e-4, t_s[1] - t_s[0])
    )
    if end_slope_deg_s is not None:
        vel_dense[-1] = np.asarray(end_slope_deg_s, dtype=np.float64)
    elif settle_end:
        vel_dense[-1] = 0.0
    else:
        vel_dense[-1] = (frames[-1] - frames[-2]) / max(1e-4, t_s[-1] - t_s[-2])

    if m_cnt > 2:
        dt_prev = np.maximum(1e-4, t_s[1:-1] - t_s[:-2])[:, None]
        dt_next = np.maximum(1e-4, t_s[2:] - t_s[1:-1])[:, None]
        d_prev = (frames[1:-1] - frames[:-2]) / dt_prev
        d_next = (frames[2:] - frames[1:-1]) / dt_next
        same_dir = (d_prev * d_next) > 1e-9
        w1 = 2.0 * dt_next + dt_prev
        w2 = dt_next + 2.0 * dt_prev
        denom = np.where(
            same_dir,
            (w1 / np.where(same_dir, d_prev, 1.0)) + (w2 / np.where(same_dir, d_next, 1.0)),
            1.0,
        )
        harm = np.where(same_dir, (w1 + w2) / denom, 0.0)
        cap = 3.0 * np.minimum(np.abs(d_prev), np.abs(d_next))
        vel_dense[1:-1] = np.clip(harm, -cap, cap)

    selected_set = {0, m_cnt - 1}

    def _build_candidate(sel_sorted: list[int]) -> tuple[dict[str, object], np.ndarray]:
        k_t_ms = frame_t_ms[sel_sorted]
        k_q_cd = np.clip(np.rint(frames[sel_sorted] * 100.0), -32000, 32000).astype(np.int64)
        k_q = k_q_cd.astype(np.float64) * 0.01
        k_m = vel_dense[sel_sorted].copy()
        dt_k = np.maximum(1e-4, (k_t_ms[1:] - k_t_ms[:-1]).astype(np.float64) * 0.001)[:, None]
        sec = (k_q[1:] - k_q[:-1]) / dt_k
        if len(sel_sorted) > 2:
            s0 = sec[:-1]
            s1 = sec[1:]
            same = (s0 * s1) > 1e-9
            cap_k = 3.0 * np.minimum(np.abs(s0), np.abs(s1))
            k_m[1:-1] = np.where(same, np.clip(k_m[1:-1], -cap_k, cap_k), 0.0)
        if start_slope_deg_s is None:
            s_first = sec[0]
            k_m[0] = np.where(
                (k_m[0] * s_first) > 0.0,
                np.clip(k_m[0], -3.0 * np.abs(s_first), 3.0 * np.abs(s_first)),
                0.0,
            )
        if end_slope_deg_s is None:
            if settle_end:
                k_m[-1] = 0.0
            else:
                s_last = sec[-1]
                k_m[-1] = np.where(
                    (k_m[-1] * s_last) > 0.0,
                    np.clip(k_m[-1], -3.0 * np.abs(s_last), 3.0 * np.abs(s_last)),
                    0.0,
                )
        k_m_x10 = np.clip(np.rint(k_m * 10.0), -32000, 32000).astype(np.int64)
        interval_sup = [
            int(sup_masks[(sel_sorted[k_i] + sel_sorted[k_i + 1]) // 2])
            for k_i in range(len(sel_sorted) - 1)
        ] + [int(sup_masks[sel_sorted[-1]])]
        wire: dict[str, object] = {
            "k": "spline",
            "spd": spd,
            "dur_ms": int(dur_ms),
            "settle": bool(settle_end),
            **({"stand": True} if is_stand else {}),
            "t_ms": [int(v) for v in k_t_ms.tolist()],
            "sup": interval_sup,
            "q_cd": [int(v) for v in k_q_cd.reshape(-1).tolist()],
            "m_dps_x10": [int(v) for v in k_m_x10.reshape(-1).tolist()],
        }
        recon = reconstruct_wire_spline_deg(wire, frame_t_ms)
        err = np.amax(np.abs(recon - frames), axis=1)
        return wire, err

    target_k = min(max_knots, m_cnt)
    while True:
        sel_sorted = sorted(selected_set)
        wire_seg, frame_err = _build_candidate(sel_sorted)
        max_err = float(np.amax(frame_err))
        if max_err <= tol_deg or len(sel_sorted) >= target_k:
            return wire_seg, max_err
        masked_err = frame_err.copy()
        masked_err[sel_sorted] = -1.0
        best_idx = int(np.argmax(masked_err))
        if masked_err[best_idx] <= 0.0:
            return wire_seg, max_err
        selected_set.add(best_idx)


def _encode_trajectory_wire_segments(
    seg: dict,
    *,
    max_knots_per_seg: int = 18,
    tol_deg: float = 0.15,
    split_err_deg: float = 4.5,
) -> list[dict[str, object]]:
    """Encode a `trajectory_goal` into 1 (or more for long multi-cycle dances) C1 `spline` segments."""
    frames = np.asarray(seg["frames_deg"], dtype=np.float64)
    sup = np.asarray(seg["frames_support"], dtype=np.float64)
    total_dur = max(0.02, float(seg["duration_s"]))
    settle_end = bool(seg.get("settle_end", True))
    is_stand = bool(seg.get("is_stand", False))
    spd = float(seg["speed_scale"])

    def _fit_range(i0: int, i1: int, is_final: bool, depth: int) -> list[dict[str, object]]:
        sub_f = frames[i0 : i1 + 1]
        sub_s = sup[i0 : i1 + 1]
        frac = (i1 - i0) / max(1, len(frames) - 1)
        sub_dur = max(0.04, total_dur * frac)
        dt_frame = total_dur / max(1, len(frames) - 1)
        s_slope = (
            (frames[i0 + 1] - frames[i0 - 1]) / max(1e-4, 2.0 * dt_frame)
            if 0 < i0 < len(frames) - 1
            else None
        )
        e_slope = (
            (frames[i1 + 1] - frames[i1 - 1]) / max(1e-4, 2.0 * dt_frame)
            if (not is_final and 0 < i1 < len(frames) - 1)
            else None
        )
        wire, err = fit_c1_hermite_knots(
            sub_f,
            sub_s,
            sub_dur,
            settle_end=(settle_end if is_final else False),
            is_stand=(is_stand if is_final else False),
            speed_scale=spd,
            max_knots=max_knots_per_seg,
            tol_deg=tol_deg,
            start_slope_deg_s=s_slope,
            end_slope_deg_s=e_slope,
        )
        if err > split_err_deg and (i1 - i0) >= 8 and depth < 3:
            mid = (i0 + i1) // 2
            return _fit_range(i0, mid, False, depth + 1) + _fit_range(mid, i1, is_final, depth + 1)
        return [wire]

    return _fit_range(0, len(frames) - 1, True, 0)


def encode_pose_program_chunks(
    run_segments: list[dict],
    *,
    stand_ref_deg: list[float] | tuple[float, ...] = STAND_ANGLES_DEG,
) -> list[list[tuple[dict[str, object], dict]]]:
    """Convert contiguous pose/trajectory/oscillate/hold segments into wire-bounded `pose_program` chunks.

    Each returned chunk is a list of `(wire_segment_dict, source_segment_dict)` pairs obeying
    `<= POSE_PROGRAM_MAX_SEGMENTS` (8) and `<= POSE_PROGRAM_MAX_KNOTS` (20) total spline knots.
    """
    pairs: list[tuple[dict[str, object], dict]] = []
    for seg in run_segments:
        kind = seg["kind"]
        action = seg["action"]
        if kind == "pose_goal":
            goal_deg = list(seg["goal_deg"])
            is_stand_op = bool(
                seg.get("is_stand")
                or action.get("name") == "stand"
                or max(abs(goal_deg[i] - float(stand_ref_deg[i])) for i in range(12)) <= 1.5
            )
            from_nonstand = bool(seg.get("from_nonstanding"))
            wire_pose: dict[str, object] = {
                "k": "pose",
                "q_cd": [_clamp_int(v * 100.0, -32000, 32000) for v in goal_deg],
                "sup": support_mask_from_list(seg["leg_support"]),
                "spd": _clamp_int(float(seg["speed_scale"]) * 100.0, 10, 100),
                "dur_ms": _clamp_int(float(seg["duration_s"]) * 1000.0, 20, 30000),
                **({"stand": True} if is_stand_op else {}),
                **({"from_nonstand": True} if from_nonstand else {}),
            }
            pairs.append((wire_pose, seg))
        elif kind == "trajectory_goal":
            for ws in _encode_trajectory_wire_segments(seg):
                pairs.append((ws, seg))
        elif kind == "oscillate_goal":
            j_indices = [int(j) for j in seg["joint_indices"]]
            mask = 0
            base_deg = list(seg["base_deg"])
            amp_cd = [0] * 12
            for j_idx, c_deg, a_deg in zip(j_indices, seg["centers_deg"], seg["amplitudes_deg"]):
                if 0 <= j_idx < 12:
                    mask |= 1 << j_idx
                    base_deg[j_idx] = float(c_deg)
                    amp_cd[j_idx] = _clamp_int(float(a_deg) * 100.0, -32000, 32000)
            end_deg = list(seg["end_deg"])
            if mask == 0:
                pairs.append(
                    (
                        {
                            "k": "pose",
                            "q_cd": [_clamp_int(v * 100.0, -32000, 32000) for v in end_deg],
                            "sup": support_mask_from_list(seg["leg_support"]),
                            "spd": _clamp_int(float(seg["speed_scale"]) * 100.0, 10, 100),
                            "dur_ms": _clamp_int(float(seg["duration_s"]) * 1000.0, 20, 30000),
                        },
                        seg,
                    )
                )
            else:
                pairs.append(
                    (
                        {
                            "k": "osc",
                            "base_cd": [_clamp_int(v * 100.0, -32000, 32000) for v in base_deg],
                            "end_cd": [_clamp_int(v * 100.0, -32000, 32000) for v in end_deg],
                            "amp_cd": amp_cd,
                            "mask": mask,
                            "hz_milli": _clamp_int(float(seg["hz"]) * 1000.0, 100, 6000),
                            "cycles_x100": _clamp_int(float(seg["cycles"]) * 100.0, 10, 5000),
                            "sup": support_mask_from_list(seg["leg_support"]),
                            "spd": _clamp_int(float(seg["speed_scale"]) * 100.0, 10, 100),
                            "dur_ms": _clamp_int(float(seg["duration_s"]) * 1000.0, 20, 30000),
                        },
                        seg,
                    )
                )
        elif kind == "hold":
            rem_ms = max(20, int(round(float(seg["seconds"]) * 1000.0)))
            while rem_ms > 0:
                step_ms = min(30000, max(20, rem_ms))
                pairs.append(({"k": "hold", "dur_ms": step_ms}, seg))
                rem_ms -= step_ms
                if 0 < rem_ms < 20:
                    rem_ms = 20
        else:
            raise ValueError(f"Unsupported pose_program segment kind: {kind}")

    chunks: list[list[tuple[dict[str, object], dict]]] = []
    cur_chunk: list[tuple[dict[str, object], dict]] = []
    cur_knots = 0
    for ws, src in pairs:
        k_cnt = len(ws["t_ms"]) if ws["k"] == "spline" else 0  # type: ignore[arg-type]
        if cur_chunk and (
            len(cur_chunk) >= POSE_PROGRAM_MAX_SEGMENTS
            or (cur_knots + k_cnt) > POSE_PROGRAM_MAX_KNOTS
        ):
            chunks.append(cur_chunk)
            cur_chunk = []
            cur_knots = 0
        cur_chunk.append((ws, src))
        cur_knots += k_cnt
    if cur_chunk:
        chunks.append(cur_chunk)
    return chunks


def _sample_snapshot(obs: dict) -> dict:
    return {
        "time_us": (obs.get("feedback") or {}).get("device_us"),
        "joints": {
            j: (obs["joints"][j].get("filtered_model_deg", obs["joints"][j].get("model_deg")))
            for j in JOINTS
            if j in (obs.get("joints") or {})
        },
        "imu": obs.get("imu"),
    }


def _yaw_deg_from_wxyz(orientation_wxyz: object) -> float | None:
    if not isinstance(orientation_wxyz, (list, tuple)) or len(orientation_wxyz) != 4:
        return None
    try:
        w, x, y, z = (float(v) for v in orientation_wxyz)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (w, x, y, z)):
        return None
    norm = math.sqrt(w * w + x * x + y * y + z * z)
    if norm < 1e-6:
        return None
    w, x, y, z = w / norm, x / norm, y / norm, z / norm
    return math.degrees(math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z)))


async def _execute_gait_segment(
    bridge,
    job: dict,
    seg: dict,
    obs: dict,
    *,
    sequence_options: dict,
) -> None:
    """Execute a bounded `gait` / `step` segment, using closed-loop IMU yaw termination when `turn_deg` is set."""
    from ..program import gait_intents

    robot = job["robot_id"]
    gateway = bridge.gateway
    args = dict(seg["arguments"])
    turn_deg = seg.get("turn_deg", (seg.get("action") or {}).get("turn_deg"))
    command_name = str(args.get("command", "walk"))

    if turn_deg is not None and command_name in ("left", "right"):
        target_deg = max(15.0, min(180.0, float(turn_deg)))
        connection = gateway._connection(robot)
        conn_features = set(getattr(connection, "features", ()) or ()) | set(obs.get("features") or ())
        yaw0 = None
        init_stamp = None
        if "locomotion_v1" in conn_features and hasattr(gateway, "body_sensor_observation"):
            try:
                sensor0 = gateway.body_sensor_observation(robot)
                imu0 = sensor0.get("imu") if isinstance(sensor0, dict) else None
                if isinstance(imu0, dict) and imu0.get("available", True) is not False and imu0.get("fresh", True) is not False:
                    yaw0 = _yaw_deg_from_wxyz(imu0.get("orientation_wxyz"))
                    init_stamp = (
                        imu0.get("timestamp_us"),
                        imu0.get("received_monotonic_s"),
                        (sensor0.get("feedback") or {}).get("device_us"),
                    )
            except Exception:
                yaw0 = None

        if yaw0 is not None:
            direction = "turn_l" if command_name == "left" else "turn_r"
            turn_sign = 1.0 if direction == "turn_l" else -1.0
            speed_int = _clamp_int(float(args.get("speed_pct", 70.0)), 10, 100)
            tol_deg = min(4.0, max(1.5, 0.10 * target_deg))
            imu_wake = asyncio.Event()

            def _on_imu(ev: dict) -> None:
                if ev.get("robot_id") == robot and ev.get("t") == "imu":
                    imu_wake.set()

            if hasattr(gateway, "subscribe_events"):
                gateway.subscribe_events(_on_imu)
            try:
                walk_seq = await gateway.queue_intent(
                    "walk",
                    {"dir": direction, "gait": "walk", "speed": speed_int, "steps": 0},
                    robot_id=robot,
                    **sequence_options,
                )
                sequence_options.clear()
                pending = getattr(connection, "pending", {}).get(walk_seq)
                if pending is not None and hasattr(pending, "acknowledgement"):
                    ack = await asyncio.shield(pending.acknowledgement)
                    if ack.get("t") != "ack":
                        raise RuntimeError("Body rejected closed-loop turn: " + str(ack))

                prev_yaw = yaw0
                accum_signed_deg = 0.0
                imu_advanced = False
                clock_fn = getattr(gateway, "clock", None)
                t_start = float(clock_fn()) if callable(clock_fn) else 0.0
                est_open_loop_s = max(0.35, float(args.get("cycles", 2)) * 0.65)
                max_turn_s = max(3.5, target_deg / 12.0 + 2.5)
                sent_finish = False

                while True:
                    cur_pending = getattr(connection, "pending", {}).get(walk_seq)
                    if cur_pending is None or cur_pending.future.done():
                        break
                    imu_wake.clear()
                    try:
                        await asyncio.wait_for(imu_wake.wait(), timeout=0.02)
                    except asyncio.TimeoutError:
                        pass

                    now_s = float(clock_fn()) if callable(clock_fn) else (t_start + 0.02)
                    elapsed_s = max(0.0, now_s - t_start)
                    try:
                        cur_sensor = gateway.body_sensor_observation(robot)
                        cur_imu = (cur_sensor.get("imu") or {}) if isinstance(cur_sensor, dict) else {}
                        cur_yaw = _yaw_deg_from_wxyz(cur_imu.get("orientation_wxyz"))
                        cur_stamp = (
                            cur_imu.get("timestamp_us"),
                            cur_imu.get("received_monotonic_s"),
                            (cur_sensor.get("feedback") or {}).get("device_us"),
                        )
                        if cur_stamp != init_stamp:
                            imu_advanced = True
                        if cur_yaw is not None:
                            step_dyaw = ((cur_yaw - prev_yaw + 180.0) % 360.0) - 180.0
                            prev_yaw = cur_yaw
                            accum_signed_deg += step_dyaw * turn_sign
                    except Exception:
                        pass

                    reached = accum_signed_deg >= max(5.0, target_deg - tol_deg)
                    frozen_imu_fallback = (not imu_advanced) and elapsed_s >= est_open_loop_s
                    if reached or frozen_imu_fallback or elapsed_s >= max_turn_s:
                        @asynccontextmanager
                        async def _retain_turn_owner(_seq: int):
                            yield

                        finish_seq = await gateway.queue_intent(
                            "walk",
                            {"dir": direction, "gait": "walk", "steps": 0, "speed": 0, "update": walk_seq},
                            robot_id=robot,
                            on_sequence=_retain_turn_owner,
                        )
                        sent_finish = True
                        await bridge._receipt(job, finish_seq, obs["epoch"], acknowledgement=True)
                        break

                await bridge._receipt(job, walk_seq, obs["epoch"])
                return
            finally:
                if hasattr(gateway, "unsubscribe_events"):
                    gateway.unsubscribe_events(_on_imu)

    for intent in gait_intents(args):
        seq = await gateway.queue_intent("walk", intent, robot_id=robot, **sequence_options)
        sequence_options.clear()
        await bridge._receipt(job, seq, obs["epoch"])


async def _execute_onchip_pose_program(
    bridge,
    job: dict,
    program: list[dict],
    obs: dict,
    *,
    segments: list[dict],
    manifold: PoseManifold,
    live_body,
    generation_index: int,
    sequence_options: dict,
):
    """Execute compiled NeuralPose segments on-chip via compact `neural_pose_v1` `pose_program` frames."""
    robot = job["robot_id"]
    gateway = bridge.gateway
    stand_ref_deg, _ = manifold.project_angles_deg(STAND_ANGLES_DEG, body=live_body)

    async def _arm_via_stand(connection) -> None:
        stand_seq = await gateway.queue_intent("stand", {}, robot_id=robot, **sequence_options)
        sequence_options.clear()
        stand_res = await gateway.wait_terminal(stand_seq, robot_id=robot, epoch=connection.epoch, timeout=15.0)
        job["receipts"].append(stand_res)
        bridge.record(job, "command_receipt", stand_res, sequence=stand_seq)

    async def _dispatch_pose_chunk(wire_segments: list[dict[str, object]]) -> int:
        connection = gateway._connection(robot)
        status_dict = getattr(connection, "last_status", None) or {}
        if bool(status_dict.get("output_fault")):
            await _arm_via_stand(connection)
            connection = gateway._connection(robot)

        for attempt in range(2):
            if hasattr(gateway, "queue_pose_program"):
                seq = await gateway.queue_pose_program(
                    wire_segments,
                    robot_id=robot,
                    **sequence_options,
                )
            else:
                seq = await connection.send_command(
                    {"t": "pose_program", "segments": wire_segments},
                    received_at=gateway.clock(),
                    **sequence_options,
                )
            sequence_options.clear()
            pending = getattr(connection, "pending", {}).get(seq)
            if pending is not None and hasattr(pending, "acknowledgement"):
                ack = await asyncio.shield(pending.acknowledgement)
                job["receipts"].append(ack)
                bridge.record(job, "command_receipt", ack, sequence=seq)
                if ack.get("t") != "ack":
                    if attempt == 0 and ack.get("code") in ("limit", "busy", "reference", "state"):
                        await _arm_via_stand(connection)
                        connection = gateway._connection(robot)
                        continue
                    raise RuntimeError("Body rejected pose_program: " + str(ack))
            await bridge._receipt(job, seq, connection.epoch)
            return seq
        raise RuntimeError("Body rejected pose_program after stand recovery")

    def _finalize_source_segment(seg: dict, before_sensor: dict, receipt_start: int) -> None:
        idx = seg["index"]
        end_idx = int(seg.get("end_index", idx))
        action = seg["action"]
        kind = seg["kind"]
        args = action.get("arguments") or {}

        job["completed_operation_index"] = end_idx
        job["completed_action"] = copy.deepcopy(action)
        job["current_action"] = None
        job["packet_progress"] = None

        after_sensor = gateway.body_sensor_observation(robot)
        initial_rec = {**_sample_snapshot(before_sensor), "action": action}
        if action["name"] in ("move", "pose") and kind == "pose_goal":
            moving = [args["joint"]] if action["name"] == "move" else list(args["joints"])
            targets = [args["angle_deg"]] if action["name"] == "move" else list(args["angles_deg"])
            ref = args.get("reference", "absolute")
            home_map = {j: (obs["joints"][j].get("home_deg", 0.0)) for j in JOINTS}
            start_map = {j: seg["start_deg"][i] for i, j in enumerate(JOINTS)}
            initial_rec["correction_delta_deg"] = {
                j: (
                    angle
                    if ref == "current"
                    else angle + (home_map[j] if ref == "home" else 0.0) - start_map[j]
                )
                for j, angle in zip(moving, targets)
            }
        after_rec = _sample_snapshot(after_sensor)
        after_rec["receipts"] = copy.deepcopy(job["receipts"][receipt_start:])
        job["history"].extend([initial_rec, after_rec])
        bridge.record(
            job,
            "operation_completed",
            {
                "generation_index": generation_index,
                "action_index": idx,
                "before": initial_rec,
                "after": after_rec,
            },
        )

    seg_pos = 0
    n_segs = len(segments)
    while seg_pos < n_segs:
        seg = segments[seg_pos]
        kind = seg["kind"]
        idx = seg["index"]
        end_idx = int(seg.get("end_index", idx))
        action = seg["action"]
        args = action.get("arguments") or {}

        if kind == "face":
            job["operation_index"] = idx
            job["current_action"] = action
            job["remaining_program"] = copy.deepcopy(program[end_idx + 1 :])
            job["packet_progress"] = None
            bridge.record(
                job,
                "operation_started",
                {
                    "generation_index": generation_index,
                    "action_index": idx,
                    "action": action,
                    "observation": obs,
                },
            )
            scoped = bool(
                job.get("sustain_face")
                or job.get("coarticulation_face_token")
                or any(item["name"] != "face" for item in program)
            )
            face_feedback = "face_feedback_v1" in (obs.get("features") or ())
            face_token = (
                job.get("face_token")
                or job.get("coarticulation_face_token")
                or ("fs_" + uuid4().hex[:24])
            ) if scoped else None
            face_params: dict[str, object] = {"expr": seg["expr"]}
            if scoped and face_token:
                face_params["token"] = face_token
                if job.get("sustain_face") and face_feedback:
                    face_params["background"] = False
                    face_params["timeout_ms"] = int(job.get("face_timeout_ms") or 15000)
            seq = await gateway.queue_intent(
                "face",
                face_params,
                robot_id=robot,
            )
            if scoped:
                job["face_token"] = face_token
                job["last_face_expr"] = seg["expr"]
            bridge.record(
                job,
                "face_submitted",
                {
                    "expression": seg["expr"],
                    "scope": "program" if scoped else "normal_face_selection",
                    "generation_index": generation_index,
                    "action_index": idx,
                },
                sequence=seq,
            )
            job["completed_operation_index"] = idx
            job["current_action"] = None
            seg_pos += 1
            if seg_pos == n_segs:
                obs = await bridge.connected_observation(job)
                job["observation"] = obs
            continue

        if kind in ("pose_goal", "trajectory_goal", "oscillate_goal", "hold"):
            run_end = seg_pos + 1
            while run_end < n_segs and segments[run_end]["kind"] in (
                "pose_goal",
                "trajectory_goal",
                "oscillate_goal",
                "hold",
            ):
                run_end += 1
            run_segments = segments[seg_pos:run_end]
            chunks = encode_pose_program_chunks(run_segments, stand_ref_deg=stand_ref_deg)
            started_ids: set[int] = set()

            for chunk in chunks:
                before_sensor = gateway.body_sensor_observation(robot)
                live_start_deg = usable_joint_angles_deg(before_sensor)
                receipt_start = len(job["receipts"])
                chunk_sources: list[dict] = []
                for _, src_seg in chunk:
                    if id(src_seg) not in started_ids:
                        started_ids.add(id(src_seg))
                        s_idx = src_seg["index"]
                        s_end_idx = int(src_seg.get("end_index", s_idx))
                        s_act = src_seg["action"]
                        job["operation_index"] = s_idx
                        job["current_action"] = s_act
                        job["remaining_program"] = copy.deepcopy(program[s_end_idx + 1 :])
                        job["packet_progress"] = None
                        bridge.record(
                            job,
                            "operation_started",
                            {
                                "generation_index": generation_index,
                                "action_index": s_idx,
                                "action": s_act,
                                "observation": obs,
                            },
                        )
                        if src_seg["kind"] == "trajectory_goal":
                            bridge.record(
                                job,
                                "motion_prepared",
                                {
                                    "action_index": s_idx,
                                    "end_action_index": s_end_idx,
                                    "start": {j: live_start_deg[i] for i, j in enumerate(JOINTS)},
                                    "target": {j: src_seg["end_deg"][i] for i, j in enumerate(JOINTS)},
                                    "control": "neural_pose_v1_spline",
                                    "duration_s": float(src_seg["duration_s"]),
                                    "settle_end": bool(src_seg.get("settle_end", True)),
                                },
                            )
                        elif src_seg["kind"] == "pose_goal":
                            bridge.record(
                                job,
                                "motion_prepared",
                                {
                                    "action_index": s_idx,
                                    "start": {j: live_start_deg[i] for i, j in enumerate(JOINTS)},
                                    "target": {j: src_seg["goal_deg"][i] for i, j in enumerate(JOINTS)},
                                    "control": "neural_pose_v1",
                                    "duration_s": float(src_seg["duration_s"]),
                                },
                            )
                        elif src_seg["kind"] == "oscillate_goal":
                            bridge.record(
                                job,
                                "motion_prepared",
                                {
                                    "action_index": s_idx,
                                    "target": {j: src_seg["end_deg"][i] for i, j in enumerate(JOINTS)},
                                    "control": "neural_pose_v1",
                                    "duration_s": float(src_seg["duration_s"]),
                                },
                            )
                    if not chunk_sources or chunk_sources[-1] is not src_seg:
                        chunk_sources.append(src_seg)

                wire_segments = [ws for ws, _ in chunk]
                await _dispatch_pose_chunk(wire_segments)
                for src_seg in chunk_sources:
                    _finalize_source_segment(src_seg, before_sensor, receipt_start)

            seg_pos = run_end
            if seg_pos == n_segs:
                obs = await bridge.connected_observation(job)
                job["observation"] = obs
            continue

        job["operation_index"] = idx
        job["current_action"] = action
        job["remaining_program"] = copy.deepcopy(program[end_idx + 1 :])
        job["packet_progress"] = None
        bridge.record(
            job,
            "operation_started",
            {
                "generation_index": generation_index,
                "action_index": idx,
                "action": action,
                "observation": obs,
            },
        )
        before_sensor = gateway.body_sensor_observation(robot)
        receipt_start = len(job["receipts"])
        if kind == "gait":
            await _execute_gait_segment(bridge, job, seg, obs, sequence_options=sequence_options)
        elif kind in ("stop", "release"):
            detach = kind == "release"
            seq = await gateway.estop(robot_id=robot, detach=detach, **sequence_options)
            sequence_options.clear()
            await bridge._receipt(job, seq, obs["epoch"], acknowledgement=True)
        _finalize_source_segment(seg, before_sensor, receipt_start)
        seg_pos += 1
        if seg_pos == n_segs:
            obs = await bridge.connected_observation(job)
            job["observation"] = obs

    return obs


async def execute_neural_pose_program(
    bridge,
    job: dict,
    program: list[dict],
    obs: dict,
    *,
    generation_index: int,
    sequence_options: dict,
    runtime: NeuralPoseRuntime,
):
    """Execute a Freestyle or Motion Library program through the 50 Hz Neural Pose policy."""
    robot = job["robot_id"]
    gateway = bridge.gateway
    connection0 = gateway._connection(robot)
    conn_features = set(getattr(connection0, "features", ()) or ()) | set(obs.get("features") or ())
    use_onchip = "neural_pose_v1" in conn_features

    actor = None
    if use_onchip:
        if hasattr(runtime, "manifold"):
            manifold = runtime.manifold()
        else:
            loaded = runtime.load()
            manifold = loaded[1] if loaded is not None else PoseManifold()
    else:
        loaded = runtime.load()
        if loaded is None:
            raise RuntimeError("Neural pose policy is not available")
        actor, manifold = loaded

    start_index = int(job.get("start_index", 0))
    sub_program = program[start_index:]
    if not sub_program:
        return obs

    snap = await gateway.status_snapshot()
    cal_joints = (((snap.get("robots") or {}).get(robot) or {}).get("calibration") or {}).get("joints")
    live_body = manifold.body_for_calibration(cal_joints)

    segments = await asyncio.to_thread(compile_goal_segments, sub_program, obs, manifold, live_body=live_body)
    for seg in segments:
        seg["index"] += start_index
        if "end_index" in seg:
            seg["end_index"] += start_index

    if use_onchip:
        return await _execute_onchip_pose_program(
            bridge,
            job,
            program,
            obs,
            segments=segments,
            manifold=manifold,
            live_body=live_body,
            generation_index=generation_index,
            sequence_options=sequence_options,
        )

    tick_event = asyncio.Event()

    def _on_gateway_event(event: dict):
        if event.get("robot_id") == robot and event.get("t") == "imu":
            tick_event.set()

    gateway.subscribe_events(_on_gateway_event)
    walk_seq: int | None = None
    history = PoseObservationHistory()
    sample_idx = 0
    init_deg, prev_action = manifold.project_angles_deg(usable_joint_angles_deg(obs), body=live_body)
    stand_ref_deg, _ = manifold.project_angles_deg(STAND_ANGLES_DEG, body=live_body)
    cmd_q_rad = torch.tensor(init_deg, dtype=torch.float64, device=live_body.device).reshape(1, 12) * (
        math.pi / 180.0
    )
    hold_goal_deg, hold_goal_foot = list(init_deg), list(prev_action)
    hold_support = manifold.infer_leg_support(hold_goal_deg)

    async def _wait_next_tick(tick_started_at: float) -> None:
        target_next = tick_started_at + 0.020
        wait_s = target_next - gateway.clock()
        if wait_s <= 0.001:
            await asyncio.sleep(0.001)
            return
        try:
            await asyncio.wait_for(tick_event.wait(), timeout=wait_s)
        except asyncio.TimeoutError:
            return
        rem = target_next - gateway.clock()
        if rem > 0.002:
            await asyncio.sleep(rem)
        else:
            await asyncio.sleep(0)

    async def _arm_via_stand(connection) -> None:
        stand_seq = await gateway.queue_intent("stand", {}, robot_id=robot, **sequence_options)
        sequence_options.clear()
        stand_res = await gateway.wait_terminal(stand_seq, robot_id=robot, epoch=connection.epoch, timeout=15.0)
        job["receipts"].append(stand_res)
        bridge.record(job, "command_receipt", stand_res, sequence=stand_seq)

    async def _ensure_host_stream():
        nonlocal walk_seq, sample_idx, prev_action, cmd_q_rad
        connection = gateway._connection(robot)
        if walk_seq is not None and connection._owns_walk(walk_seq) and walk_seq in connection.pending:
            return connection
        if "walk_nominal_v1" not in connection.features:
            raise ValueError(f"Robot {robot} does not advertise walk_nominal_v1 for 50 Hz neural pose control")
        status_dict = getattr(connection, "last_status", None) or {}
        if bool(status_dict.get("output_fault")):
            await _arm_via_stand(connection)
            connection = gateway._connection(robot)
        history.reset()
        sample_idx = 0

        for attempt in range(2):
            cur_obs = gateway.body_sensor_observation(robot)
            cur_deg, prev_action = manifold.project_angles_deg(usable_joint_angles_deg(cur_obs), body=live_body)
            cmd_q_rad = torch.tensor(cur_deg, dtype=torch.float64, device=live_body.device).reshape(1, 12) * (
                math.pi / 180.0
            )
            cmd_q_rad, _ = live_body.pwm(cmd_q_rad)
            seq = await gateway.queue_intent(
                "walk",
                {
                    "dir": "fwd",
                    "gait": "walk",
                    "steps": 0,
                    "speed": 100,
                    "source": "host",
                    "twist": [0.0, 0.0, 0.0],
                    "geometry": manifold.geometry_id,
                    "reference_cd": [round(v * 100) for v in manifold.reference_joint_deg],
                },
                robot_id=robot,
                **sequence_options,
            )
            # Recovery admission runs at first body motion command; clear sequence_options thereafter
            sequence_options.clear()
            pending = connection.pending.get(seq)
            if pending is not None:
                ack = await asyncio.shield(pending.acknowledgement)
                job["receipts"].append(ack)
                bridge.record(job, "command_receipt", ack, sequence=seq)
                if ack.get("t") != "ack":
                    if attempt == 0 and ack.get("code") in ("limit", "busy", "reference", "state"):
                        await _arm_via_stand(connection)
                        connection = gateway._connection(robot)
                        continue
                    raise RuntimeError("Body rejected host pose stream: " + str(ack))
            walk_seq = seq
            break
        # Immediately seed sample 1 at the robot's current projected posture so the P4 does not
        # jump toward `reference_cd` (`feet_mm == 0`) before the first closed-loop tick arrives.
        pts0, _ = live_body.forward(cmd_q_rad.reshape(1, 4, 3))
        init_feet_mm = (pts0 - live_body.origin.unsqueeze(0)).reshape(12).cpu().tolist()
        sample_idx = 1
        await connection.send_command(
            {
                "t": "walk_target",
                "walk": walk_seq,
                "sample": sample_idx,
                "geometry": manifold.geometry_id,
                "feet_mm": init_feet_mm,
            },
            received_at=gateway.clock(),
        )
        return connection

    async def _step_50hz(
        connection,
        goal_deg: list[float],
        goal_foot_norm: list[float],
        leg_support: list[float],
        speed_scale: float,
        *,
        now: float,
    ) -> dict:
        nonlocal sample_idx, prev_action, cmd_q_rad
        if bridge.active.get(robot) != job["id"]:
            raise RuntimeError("Neural pose job was superseded")
        if walk_seq is None or not connection._owns_walk(walk_seq) or walk_seq not in connection.pending:
            raise RuntimeError("Host 50 Hz pose stream lost ownership")

        sensor = gateway.body_sensor_observation(robot)
        joints_map = sensor["joints"]
        imu = sensor["imu"]
        tracked_cmd_deg = (cmd_q_rad[0] * (180.0 / math.pi)).cpu().tolist()
        measured_deg = [joints_map[j].get("filtered_model_deg") for j in JOINTS]
        commanded_deg = [
            (
                float(joints_map[j]["commanded_model_deg"])
                if isinstance(joints_map[j].get("commanded_model_deg"), (int, float))
                else tracked_cmd_deg[i]
            )
            for i, j in enumerate(JOINTS)
        ]
        velocity_deg_s = [joints_map[j].get("velocity_deg_s") or 0.0 for j in JOINTS]
        usable_flags = [bool(joints_map[j].get("feedback_usable", False)) for j in JOINTS]

        feat = assemble_pose_features(
            measured_deg=measured_deg,
            commanded_deg=commanded_deg,
            velocity_deg_s=velocity_deg_s,
            usable_flags=usable_flags,
            orientation_wxyz=imu["orientation_wxyz"],
            angular_rate_rad_s=imu["angular_rate_rad_s"],
            acceleration_m_s2=imu["acceleration_m_s2"],
            goal_joint_deg=goal_deg,
            goal_foot_norm=goal_foot_norm,
            leg_support=leg_support,
            speed_scale=speed_scale,
            previous_action=prev_action,
        )
        dev_us = (sensor.get("feedback") or {}).get("device_us")
        t_obs = float(dev_us) / 1e6 if isinstance(dev_us, (int, float)) and dev_us > 0 else now
        obs_vec = history.push_and_project(t_obs, feat)
        act_list, _ = actor.infer_feet_mm(obs_vec)
        cmd_q_rad, prev_action, feet_mm = manifold.step_host_command(
            act_list, cmd_q_rad, speed_scale=speed_scale, body=live_body
        )

        sample_idx += 1
        await connection.send_command(
            {
                "t": "walk_target",
                "walk": walk_seq,
                "sample": sample_idx,
                "geometry": manifold.geometry_id,
                "feet_mm": feet_mm,
            },
            received_at=now,
        )
        return sensor

    try:
        for seg_pos, seg in enumerate(segments):
            idx = seg["index"]
            end_idx = int(seg.get("end_index", idx))
            action = seg["action"]
            kind = seg["kind"]
            args = action.get("arguments") or {}

            job["operation_index"] = idx
            job["current_action"] = action
            job["remaining_program"] = copy.deepcopy(program[end_idx + 1 :])
            job["packet_progress"] = None
            bridge.record(
                job,
                "operation_started",
                {
                    "generation_index": generation_index,
                    "action_index": idx,
                    "action": action,
                    "observation": obs,
                },
            )

            if kind == "face":
                scoped = bool(
                    job.get("sustain_face")
                    or job.get("coarticulation_face_token")
                    or any(item["name"] != "face" for item in program)
                )
                face_feedback = "face_feedback_v1" in (obs.get("features") or ())
                face_token = (
                    job.get("face_token")
                    or job.get("coarticulation_face_token")
                    or ("fs_" + uuid4().hex[:24])
                ) if scoped else None
                face_params: dict[str, object] = {"expr": seg["expr"]}
                if scoped and face_token:
                    face_params["token"] = face_token
                    if job.get("sustain_face") and face_feedback:
                        face_params["background"] = False
                        face_params["timeout_ms"] = int(job.get("face_timeout_ms") or 15000)
                seq = await gateway.queue_intent(
                    "face",
                    face_params,
                    robot_id=robot,
                )
                if scoped:
                    job["face_token"] = face_token
                    job["last_face_expr"] = seg["expr"]
                bridge.record(
                    job,
                    "face_submitted",
                    {
                        "expression": seg["expr"],
                        "scope": "program" if scoped else "normal_face_selection",
                        "generation_index": generation_index,
                        "action_index": idx,
                    },
                    sequence=seq,
                )
                job["completed_operation_index"] = idx
                job["current_action"] = None
                continue

            before_sensor = gateway.body_sensor_observation(robot)
            receipt_start = len(job["receipts"])

            if kind in ("pose_goal", "trajectory_goal", "oscillate_goal", "hold"):
                had_stream = walk_seq is not None
                connection = await _ensure_host_stream()
                if not had_stream:
                    before_sensor = gateway.body_sensor_observation(robot)
                t_start = gateway.clock()

                if kind == "trajectory_goal":
                    stream_dur = float(seg["duration_s"])
                    end_deg = list(seg["end_deg"])
                    end_foot = list(seg["end_foot_norm"])
                    end_support = list(seg["end_support"])
                    spd = float(seg["speed_scale"])
                    settle_end = bool(seg.get("settle_end", True))
                    is_terminal_motion = not any(s["kind"] != "face" for s in segments[seg_pos + 1 :])
                    tight_end = settle_end and (
                        bool(seg.get("is_stand"))
                        or (is_terminal_motion and all(s >= 0.5 for s in end_support))
                    )
                    settle_tail_s = (0.65 if tight_end else 0.20) if settle_end else 0.0
                    max_total_s = stream_dur + settle_tail_s
                    live_start_deg = usable_joint_angles_deg(before_sensor)
                    bridge.record(
                        job,
                        "motion_prepared",
                        {
                            "action_index": idx,
                            "end_action_index": end_idx,
                            "start": {j: live_start_deg[i] for i, j in enumerate(JOINTS)},
                            "target": {j: end_deg[i] for i, j in enumerate(JOINTS)},
                            "control": "neural_pose_50hz_spline",
                            "duration_s": stream_dur,
                            "settle_end": settle_end,
                        },
                    )
                    settled_tail_frames = 0
                    while True:
                        now = gateway.clock()
                        elapsed = now - t_start
                        tick_event.clear()
                        g_deg, g_foot, sup, step_spd = sample_goal_segment_at(
                            seg, elapsed, manifold, live_body=live_body
                        )
                        sensor_now = await _step_50hz(connection, g_deg, g_foot, sup, step_spd, now=now)
                        if not settle_end and elapsed >= stream_dur:
                            break
                        if settle_end and elapsed >= stream_dur:
                            errs = [
                                abs(float(sensor_now["joints"][j]["filtered_model_deg"]) - end_deg[i])
                                for i, j in enumerate(JOINTS)
                                if sensor_now["joints"][j].get("feedback_usable")
                                and isinstance(sensor_now["joints"][j].get("filtered_model_deg"), (int, float))
                            ]
                            ang_rate = (sensor_now.get("imu") or {}).get("angular_rate_rad_s")
                            gyro_ok = True
                            if (
                                isinstance(ang_rate, (list, tuple))
                                and len(ang_rate) == 3
                                and all(isinstance(v, (int, float)) for v in ang_rate)
                            ):
                                gyro_ok = math.sqrt(sum(float(v) * float(v) for v in ang_rate)) <= 0.44
                            if errs and max(errs) <= (5.5 if tight_end else 9.0) and (sum(errs) / len(errs)) <= (3.0 if tight_end else 5.0) and gyro_ok:
                                settled_tail_frames += 1
                                if settled_tail_frames >= 2:
                                    break
                            else:
                                settled_tail_frames = 0
                            if elapsed >= max_total_s:
                                break
                        await _wait_next_tick(now)
                    hold_goal_deg, hold_goal_foot, hold_support = end_deg, end_foot, end_support

                elif kind == "pose_goal":
                    orig_seg_goal_deg = list(seg["goal_deg"])
                    goal_deg = list(orig_seg_goal_deg)
                    goal_foot = list(seg["goal_foot_norm"])
                    support = list(seg["leg_support"])
                    spd = seg["speed_scale"]
                    duration_s = seg["duration_s"]
                    live_start_deg = usable_joint_angles_deg(before_sensor)
                    bridge.record(
                        job,
                        "motion_prepared",
                        {
                            "action_index": idx,
                            "start": {j: live_start_deg[i] for i, j in enumerate(JOINTS)},
                            "target": {j: goal_deg[i] for i, j in enumerate(JOINTS)},
                            "control": "neural_pose_50hz",
                            "duration_s": duration_s,
                        },
                    )
                    settled_frames = 0
                    prev_usable_deg: dict[int, float] = {}
                    prev_cmd_deg: list[float] | None = None
                    is_terminal_motion = not any(s["kind"] != "face" for s in segments[seg_pos + 1 :])
                    is_stand_op = bool(
                        seg.get("is_stand")
                        or action.get("name") == "stand"
                        or max(abs(goal_deg[i] - stand_ref_deg[i]) for i in range(12)) <= 1.5
                    )
                    tight_terminal_stance = is_stand_op or (
                        is_terminal_motion and all(s >= 0.5 for s in support)
                    )
                    active_set = {i for i in range(12) if abs(goal_deg[i] - live_start_deg[i]) > 2.0}
                    max_live_delta = max((abs(goal_deg[i] - live_start_deg[i]) for i in range(12)), default=0.0)
                    large_excursion = bool(seg.get("from_nonstanding") or max_live_delta > 45.0)
                    host_slew_deg_s = 545.4545454545455 * max(0.25, min(1.0, float(spd)))
                    min_settle_s = max(
                        (0.85 if is_stand_op else (0.50 if tight_terminal_stance else 0.45))
                        if large_excursion
                        else (0.35 if is_stand_op else (0.24 if tight_terminal_stance else 0.18)),
                        max_live_delta / host_slew_deg_s
                        + (0.24 if (is_stand_op and large_excursion) else 0.08),
                    )
                    max_stance_tol = 5.0 if is_stand_op else (6.0 if tight_terminal_stance else 13.0)
                    mean_tol = 2.5 if is_stand_op else (3.5 if tight_terminal_stance else 7.0)
                    max_step_tol = 0.6 if tight_terminal_stance else 1.2
                    req_settled_frames = 4 if is_stand_op else (3 if tight_terminal_stance else 2)
                    max_settle_budget_s = max(duration_s + 2.2, 4.4) if tight_terminal_stance else duration_s

                    while True:
                        now = gateway.clock()
                        elapsed = now - t_start
                        tick_event.clear()
                        sensor_now = await _step_50hz(connection, goal_deg, goal_foot, support, spd, now=now)
                        cmd_deg_now = (cmd_q_rad[0] * (180.0 / math.pi)).cpu().tolist()
                        cmd_step_max = (
                            max(abs(cmd_deg_now[i] - prev_cmd_deg[i]) for i in range(12))
                            if prev_cmd_deg is not None
                            else 0.0
                        )
                        prev_cmd_deg = cmd_deg_now
                        curr_usable_deg: dict[int, float] = {}
                        usable_errs: list[float] = []
                        free_errs: list[float] = []
                        stance_errs: list[float] = []
                        shoulder_errs: list[float] = []
                        active_errs: list[float] = []
                        active_steps: list[float] = []
                        all_usable_steps: list[float] = []
                        for i, j in enumerate(JOINTS):
                            jd = sensor_now["joints"][j]
                            if jd.get("feedback_usable") and isinstance(jd.get("filtered_model_deg"), (int, float)):
                                val = float(jd["filtered_model_deg"])
                                curr_usable_deg[i] = val
                                err_i = abs(val - goal_deg[i])
                                usable_errs.append(err_i)
                                if i in prev_usable_deg:
                                    all_usable_steps.append(abs(val - prev_usable_deg[i]))
                                if i % 3 == 0:
                                    shoulder_errs.append(err_i)
                                if support[i // 3] < 0.5:
                                    free_errs.append(err_i)
                                else:
                                    stance_errs.append(err_i)
                                if not active_set or i in active_set:
                                    active_errs.append(err_i)
                                    if i in prev_usable_deg:
                                        active_steps.append(abs(val - prev_usable_deg[i]))
                        had_prev = bool(prev_usable_deg)
                        prev_usable_deg = curr_usable_deg
                        max_cmd_meas_gap = max(
                            (abs(cmd_deg_now[i] - val) for i, val in curr_usable_deg.items()),
                            default=0.0,
                        )
                        step_rates = all_usable_steps if tight_terminal_stance else active_steps
                        if elapsed >= min_settle_s and had_prev and len(usable_errs) >= 6:
                            ang_rate = (sensor_now.get("imu") or {}).get("angular_rate_rad_s")
                            gyro_ok = True
                            if (
                                isinstance(ang_rate, (list, tuple))
                                and len(ang_rate) == 3
                                and all(isinstance(v, (int, float)) for v in ang_rate)
                            ):
                                gyro_ok = math.sqrt(sum(float(v) * float(v) for v in ang_rate)) <= 0.44
                            tracked_errs = active_errs if active_errs else usable_errs
                            mean_err = sum(tracked_errs) / len(tracked_errs)
                            stand_cmd_ok = True
                            if is_stand_op:
                                stand_cmd_ok = (
                                    max(abs(cmd_deg_now[i] - goal_deg[i]) for i in range(12)) <= 5.0
                                    and max(abs(cmd_deg_now[i] - goal_deg[i]) for i in (0, 3, 6, 9)) <= 3.5
                                    and (not shoulder_errs or max(shoulder_errs) <= 3.5)
                                )
                            cmd_steady_ok = (not tight_terminal_stance) or (
                                cmd_step_max <= max_step_tol and max_cmd_meas_gap <= 4.5
                            )
                            settled_now = (
                                (not free_errs or max(free_errs) <= 5.5)
                                and (not stance_errs or max(stance_errs) <= max_stance_tol)
                                and mean_err <= mean_tol
                                and (not step_rates or max(step_rates) <= max_step_tol)
                                and stand_cmd_ok
                                and cmd_steady_ok
                                and gyro_ok
                            )
                            if settled_now:
                                settled_frames += 1
                                if settled_frames >= req_settled_frames:
                                    break
                            else:
                                settled_frames = 0
                        else:
                            settled_frames = 0
                        if elapsed >= duration_s:
                            # On grounded terminal / stand segments, never sever the stream while
                            # `NeuralPose` itself is still commanding a lifted/in-transit foot
                            # (`max_cmd_goal_err > 5.5 deg`) or an active step is planting.
                            max_cmd_goal_err = max(abs(cmd_deg_now[i] - goal_deg[i]) for i in range(12))
                            mid_step_active = tight_terminal_stance and (
                                max_cmd_goal_err > 5.5
                                or (
                                    max_cmd_meas_gap > 4.5
                                    and (
                                        cmd_step_max > 0.35
                                        or (bool(all_usable_steps) and max(all_usable_steps) > 0.35)
                                    )
                                )
                            )
                            effective_budget_s = (
                                max_settle_budget_s + 2.6 if mid_step_active else max_settle_budget_s
                            )
                            if (
                                not tight_terminal_stance
                                or (
                                    (not stance_errs or max(stance_errs) <= 5.5)
                                    and max_cmd_meas_gap <= 4.5
                                    and max_cmd_goal_err <= 5.5
                                )
                                or elapsed >= effective_budget_s
                            ):
                                break
                        await _wait_next_tick(now)
                    hold_goal_deg, hold_goal_foot, hold_support = goal_deg, goal_foot, support

                elif kind == "oscillate_goal":
                    osc_dur = seg["cycles"] / seg["hz"]
                    total_dur = seg["duration_s"]
                    end_deg = list(seg["end_deg"])
                    _, end_foot = manifold.project_angles_deg(end_deg, body=live_body)
                    support = list(seg["leg_support"])
                    spd = seg["speed_scale"]
                    bridge.record(
                        job,
                        "motion_prepared",
                        {
                            "action_index": idx,
                            "target": {j: end_deg[i] for i, j in enumerate(JOINTS)},
                            "control": "neural_pose_50hz",
                            "duration_s": total_dur,
                        },
                    )
                    while True:
                        now = gateway.clock()
                        elapsed = now - t_start
                        tick_event.clear()
                        if elapsed < osc_dur:
                            cand = list(seg["base_deg"])
                            phase = 2.0 * math.pi * seg["hz"] * elapsed
                            for j_idx, c_deg, a_deg in zip(
                                seg["joint_indices"], seg["centers_deg"], seg["amplitudes_deg"]
                            ):
                                cand[j_idx] = c_deg + a_deg * math.sin(phase)
                            g_deg, g_foot = manifold.project_angles_deg(cand, body=live_body)
                        else:
                            g_deg, g_foot = end_deg, end_foot
                        sensor_now = await _step_50hz(connection, g_deg, g_foot, support, spd, now=now)
                        if elapsed >= total_dur:
                            break
                        await _wait_next_tick(now)
                    hold_goal_deg, hold_goal_foot, hold_support = end_deg, end_foot, support

                elif kind == "hold":
                    hold_dur = max(0.02, float(seg["seconds"]))
                    while True:
                        now = gateway.clock()
                        elapsed = now - t_start
                        tick_event.clear()
                        await _step_50hz(
                            connection, hold_goal_deg, hold_goal_foot, hold_support, 0.5, now=now
                        )
                        if elapsed >= hold_dur:
                            break
                        await _wait_next_tick(now)

            elif kind == "gait":
                if walk_seq is not None and bridge.active.get(robot) == job["id"]:
                    connection = gateway._connections.get(robot)
                    if connection is not None and connection._owns_walk(walk_seq):
                        @asynccontextmanager
                        async def _mark_gait_handoff(seq: int):
                            job["neural_pose_hold_seq"] = seq
                            yield

                        hold_seq = await gateway.estop(robot_id=robot, detach=False, on_sequence=_mark_gait_handoff)
                        await bridge._receipt(job, hold_seq, job["epoch"], acknowledgement=True)
                walk_seq = None
                await _execute_gait_segment(bridge, job, seg, obs, sequence_options=sequence_options)
                hold_goal_deg, hold_goal_foot = manifold.project_angles_deg(
                    usable_joint_angles_deg(gateway.body_sensor_observation(robot)), body=live_body
                )
                hold_support = manifold.infer_leg_support(hold_goal_deg)

            elif kind in ("stop", "release"):
                walk_seq = None
                detach = kind == "release"
                seq = await gateway.estop(robot_id=robot, detach=detach, **sequence_options)
                sequence_options.clear()
                await bridge._receipt(job, seq, obs["epoch"], acknowledgement=True)

            # Finalize operation record
            job["completed_operation_index"] = end_idx
            job["completed_action"] = copy.deepcopy(action)
            job["current_action"] = None
            job["packet_progress"] = None

            # Only hit full calibration/feedback RPC on the very last segment; intermediate
            # 50 Hz segments use zero-latency body_sensor_observation so transitions have 0 gap!
            is_last = seg_pos == len(segments) - 1
            after_sensor = gateway.body_sensor_observation(robot)
            initial_rec = {**_sample_snapshot(before_sensor), "action": action}
            if action["name"] in ("move", "pose") and kind == "pose_goal":
                moving = [args["joint"]] if action["name"] == "move" else list(args["joints"])
                targets = [args["angle_deg"]] if action["name"] == "move" else list(args["angles_deg"])
                ref = args.get("reference", "absolute")
                home_map = {j: (obs["joints"][j].get("home_deg", 0.0)) for j in JOINTS}
                start_map = {j: seg["start_deg"][i] for i, j in enumerate(JOINTS)}
                initial_rec["correction_delta_deg"] = {
                    j: (
                        angle
                        if ref == "current"
                        else angle + (home_map[j] if ref == "home" else 0.0) - start_map[j]
                    )
                    for j, angle in zip(moving, targets)
                }
            after_rec = _sample_snapshot(after_sensor)
            after_rec["receipts"] = copy.deepcopy(job["receipts"][receipt_start:])
            job["history"].extend([initial_rec, after_rec])
            bridge.record(
                job,
                "operation_completed",
                {
                    "generation_index": generation_index,
                    "action_index": idx,
                    "before": initial_rec,
                    "after": after_rec,
                },
            )
            if is_last:
                obs = await bridge.connected_observation(job)
                job["observation"] = obs

        # Lock final posture smoothly in place if our 50 Hz host stream is still active
        if walk_seq is not None and bridge.active.get(robot) == job["id"] and not job.get("cancellation_requested"):
            connection = gateway._connections.get(robot)
            if connection is not None and connection._owns_walk(walk_seq):
                @asynccontextmanager
                async def _mark_hold(seq: int):
                    job["neural_pose_hold_seq"] = seq
                    yield

                hold_seq = await gateway.estop(robot_id=robot, detach=False, on_sequence=_mark_hold)
                await bridge._receipt(job, hold_seq, job["epoch"], acknowledgement=True)
                obs = await bridge.connected_observation(job)
                job["observation"] = obs
        return obs
    except Exception:
        if walk_seq is not None and bridge.active.get(robot) == job["id"]:
            connection = gateway._connections.get(robot)
            if connection is not None and connection._owns_walk(walk_seq):
                @asynccontextmanager
                async def _mark_err_hold(seq: int):
                    job["neural_pose_hold_seq"] = seq
                    yield

                try:
                    await gateway.estop(robot_id=robot, detach=False, on_sequence=_mark_err_hold)
                except Exception:
                    pass
        raise
    finally:
        gateway.unsubscribe_events(_on_gateway_event)
