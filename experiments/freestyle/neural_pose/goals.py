"""Non-blocking goal manifold projector and Freestyle program sequencer.

Converts any Freestyle or Motion Library program (`pose`, `move`, `oscillate`,
`feet`, `body`, `stand`, `hold`, `face`, `gait`, `stop`, `release`) into smooth
closed-chain 50 Hz goal segments without brittle Cartesian IK exceptions.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
import numpy as np
try:
    import torch
except ModuleNotFoundError:
    torch = None  # type: ignore[assignment]

from .contract import JOINTS, LEGS, POSE_FOOT_SCALE_MM
from ..face_contract import available_faces

ROOT = Path(__file__).resolve().parents[3]
GEOMETRY_PATH = ROOT / "Slave/software/models/v2-12servo/geometry.json"
DEFAULT_ENV_JSON = ROOT / "build/neural-gait/microduck-v20-studya-p4/environment.json"
STAND_ANGLES_DEG = (0.0, -5.46, -62.08) * 4
SIT_ANGLES_DEG = (0.0, -21.8, -10.64, 0.0, -21.8, -10.64, 0.0, 13.74, -65.79, 0.0, 13.74, -65.79)
CROUCH_ANGLES_DEG = (0.0, -21.5, -36.0) * 4
REST_ANGLES_DEG = (0.0, -21.8, 19.98) * 4
LAY_DOWN_ANGLES_DEG = (-28.0, 33.34, 50.91) * 4

PARAMETERIZED_MOTION_PRESETS = (
    "stand",
    "sit",
    "crouch",
    "lay_down",
    "rest",
    "orient",
    "head_tilt",
    "nod",
    "perk_up",
    "wave",
    "bow",
    "stretch",
    "shrug",
)
MOTION_INTENT_FIELDS = frozenset(
    {
        "preset",
        "yaw_deg",
        "pitch_deg",
        "roll_deg",
        "dx_mm",
        "dy_mm",
        "dz_mm",
        "stance_width_deg",
        "side",
        "cycles",
        "hold_s",
        "speed_pct",
        "face",
    }
)
FREESTYLE_DSL_FORMAT = "freestyle-dsl-v1"
FREESTYLE_DSL_GBNF_PATH = ROOT / "experiments/freestyle/freestyle-dsl-v1.gbnf"
_VALID_FACES: frozenset[str] | None = None

CAD_LEG_ORDER = ("rear_left", "rear_right", "front_left", "front_right")


def _valid_face_set() -> frozenset[str]:
    global _VALID_FACES
    if _VALID_FACES is None:
        _VALID_FACES = frozenset(available_faces())
    return _VALID_FACES


def classify_posture_stance(angles_deg: list[float] | tuple[float, ...]) -> str:
    """Classify current 12-joint configuration into `stand`, `sit`, `crouch`, or `prone`."""
    if len(angles_deg) != 12:
        return "stand"
    rear_cr = 0.5 * (float(angles_deg[2]) + float(angles_deg[5]))
    front_cr = 0.5 * (float(angles_deg[8]) + float(angles_deg[11]))
    if 0.5 * (rear_cr + front_cr) > 2.0 or (rear_cr > -2.0 and front_cr > -2.0 and max(rear_cr, front_cr) > 4.0):
        return "prone"
    if rear_cr > -28.0 and (front_cr <= -32.0 or (front_cr - rear_cr) <= -8.0):
        return "sit"
    if -48.0 <= rear_cr <= -2.0 and -48.0 <= front_cr <= -2.0:
        return "crouch"
    return "stand"


def usable_joint_angles_deg(observation: dict) -> list[float]:
    """Read current 12-joint angles, falling back to commanded/home when 4th-wire is faulted."""
    pose_deg = observation.get("pose_deg")
    if "joints" not in observation and isinstance(pose_deg, (list, tuple)) and len(pose_deg) == len(JOINTS):
        return [
            float(v) if isinstance(v, (int, float)) and math.isfinite(v) else float(STAND_ANGLES_DEG[idx])
            for idx, v in enumerate(pose_deg)
        ]
    joints = observation.get("joints") or {}
    out: list[float] = []
    for idx, name in enumerate(JOINTS):
        info = joints.get(name) or {}
        measured = info.get("filtered_model_deg", info.get("model_deg"))
        commanded = info.get("commanded_model_deg")
        home = info.get("home_deg", STAND_ANGLES_DEG[idx])
        if "feedback_usable" in info:
            usable = bool(info.get("feedback_usable", False))
        else:
            usable = not bool(info.get("feedback_faults")) and commanded is None
        if usable and isinstance(measured, (int, float)) and math.isfinite(measured):
            out.append(float(measured))
        elif isinstance(commanded, (int, float)) and math.isfinite(commanded):
            out.append(float(commanded))
        elif isinstance(measured, (int, float)) and math.isfinite(measured):
            # Detached servo with uncalibrated/clipped reading: clamp toward safe home
            out.append(float(home))
        else:
            out.append(float(home))
    return out


def _ensure_native_library() -> None:
    """Use isolated cached libgait_native.so if a concurrent workspace CMake edit is in progress."""
    import ctypes
    import sys

    master_dir = str(ROOT / "Master")
    if master_dir not in sys.path:
        sys.path.insert(0, master_dir)
    import gateway.neural_gait.native as ng_native

    if getattr(ng_native, "_neural_pose_patched", False):
        return
    orig_lib = ng_native.library
    cached_so = ROOT / "experiments/freestyle/artifacts/libgait_native_cached.so"

    def _safe_library():
        try:
            return orig_lib()
        except Exception:
            if not cached_so.exists():
                raise
            lib = ctypes.CDLL(str(cached_so))
            arr = ng_native.ARRAY
            sbytes = np.ctypeslib.ndpointer(dtype=np.uint8, flags="C_CONTIGUOUS")
            lib.simulation_new.argtypes = [arr, arr, arr]
            lib.simulation_new.restype = ctypes.c_void_p
            lib.simulation_free.argtypes = [ctypes.c_void_p]
            lib.simulation_foot_geometry.argtypes = [arr]
            lib.simulation_sensor_size.restype = ctypes.c_size_t
            lib.simulation_sensor_export.argtypes = [ctypes.c_void_p, sbytes]
            lib.simulation_sensor_import.argtypes = [ctypes.c_void_p, sbytes]
            lib.simulation_imu_calibration.argtypes = [ctypes.c_void_p, arr, arr]
            lib.simulation_imu_calibration.restype = ctypes.c_int
            lib.simulation_target.argtypes = [ctypes.c_void_p, arr, arr, ctypes.c_double, ctypes.c_double, arr]
            lib.simulation_feedback.argtypes = [ctypes.c_void_p, arr, arr, arr, arr]
            lib.simulation_feedback.restype = ctypes.c_uint
            lib.simulation_arrival.argtypes = [ctypes.c_void_p, arr, ctypes.c_double, arr]
            lib.simulation_arrival.restype = ctypes.c_int
            lib.simulation_imu.argtypes = [ctypes.c_void_p, ctypes.c_double, arr, arr, arr]
            lib.simulation_foot_target.argtypes = [
                ctypes.c_void_p, arr, arr, arr, ctypes.c_double, ctypes.c_double, ctypes.c_double, arr
            ]
            lib.simulation_foot_action_scale.argtypes = [ctypes.c_void_p, arr, arr, arr]
            lib.simulation_foot_action_scale.restype = ctypes.c_int
            lib.simulation_foot_offsets_for_angles.argtypes = [ctypes.c_void_p, arr, arr, arr]
            lib.simulation_foot_offsets_for_angles.restype = ctypes.c_int
            lib.simulation_balance_configure.argtypes = [ctypes.c_void_p, arr]
            lib.simulation_balance_configure.restype = None
            lib.simulation_pwm.argtypes = [ctypes.c_void_p, arr, ctypes.c_double, ctypes.c_double, arr]
            lib.simulation_imu_status.argtypes = [ctypes.c_void_p, ctypes.c_double, arr]
            lib.simulation_walk_configure.argtypes = [ctypes.c_void_p, arr, arr, ctypes.c_int]
            lib.simulation_walk_accept.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_double]
            lib.simulation_walk_tick.argtypes = [ctypes.c_void_p, ctypes.c_double, arr, arr, ctypes.c_int, arr]
            return lib

    ng_native.library = _safe_library
    ng_native._neural_pose_patched = True


class _FastNumPyBody:
    """Zero-overhead float64 NumPy mirror of TensorBody for <1 ms 50 Hz CPU host ticks."""

    def __init__(self, body):
        self.O = body.O.detach().cpu().numpy()
        self.C = body.C.detach().cpu().numpy()
        self.A = float(body.A)
        self.r = float(body.r)
        self.L = float(body.L)
        self.b = float(body.b)
        self.a0 = float(body.a0)
        self.t0 = float(body.t0)
        self.b0 = float(body.b0)
        self.branch = float(body.branch)
        self.sign = body.sign.detach().cpu().numpy()
        self.translation = body.translation.detach().cpu().numpy()
        self.shoulder = body.shoulder.detach().cpu().numpy()
        self.mirror = body.mirror.detach().cpu().numpy()
        self.reference = body.reference.detach().cpu().numpy()
        self.home = body.home.detach().cpu().numpy()
        self.pulse_home = body.pulse_home.detach().cpu().numpy()
        self.pulse_scale = body.pulse_scale.detach().cpu().numpy()
        self.low = body.low.detach().cpu().numpy()
        self.high = body.high.detach().cpu().numpy()
        self.q0 = body.q0.detach().cpu().numpy()
        self.origin = body.origin.detach().cpu().numpy()
        self.scale = body.scale.detach().cpu().numpy()
        self.tick_us = float(body.tick_us)
        self.projection_fractions = body.projection_fractions.detach().cpu().numpy()
        self.cb0 = math.cos(self.b0)
        self.sb0 = math.sin(self.b0)
        self.length2 = self.reference[:, 0] ** 2 + self.reference[:, 2] ** 2
        self.length = np.sqrt(self.length2)
        self.dx0, self.dz0, self.bc0, self.bs0, *_ = self.seed(self.q0)
        oldt = self.t0 + self.q0[:, 2]
        self.crank_branch = (
            (self.dx0 + self.b * self.bc0 - self.C[0]) * np.sin(oldt)
            - (self.dz0 + self.b * self.bs0 - self.C[1]) * np.cos(oldt)
        )

    @staticmethod
    def _wrap(x: np.ndarray) -> np.ndarray:
        return np.arctan2(np.sin(x), np.cos(x))

    @staticmethod
    def _circle(d2: np.ndarray, radius: float | np.ndarray, other: float | np.ndarray):
        safe = np.maximum(d2, 1e-8)
        along = (radius * radius - other * other + d2) / (2.0 * safe)
        height = np.sqrt(np.maximum(radius * radius / safe - along * along, 0.0))
        valid = (d2 > 1e-8) & (d2 >= (radius - other) ** 2) & (d2 <= (radius + other) ** 2)
        return along, height, valid

    def seed(self, q: np.ndarray):
        a = q[..., 1] + self.a0
        t = q[..., 2] + self.t0
        dx = self.O[0] + self.A * np.cos(a)
        dz = self.O[1] + self.A * np.sin(a)
        x = self.C[0] + self.r * np.cos(t) - dx
        z = self.C[1] + self.r * np.sin(t) - dz
        along, height, valid = self._circle(x * x + z * z, self.b, self.L)
        height = height * self.branch
        bc = (along * x - height * z) / self.b
        bs = (along * z + height * x) / self.b
        lc = bc * self.cb0 + bs * self.sb0
        ls = bs * self.cb0 - bc * self.sb0
        return dx, dz, bc, bs, lc, ls, valid

    def forward(self, q: np.ndarray):
        dx, dz, _, _, lc, ls, valid = self.seed(q)
        h = q[..., 0]
        ch = np.cos(h)
        sh = np.sin(h)
        x = dx + lc * self.reference[:, 0] - ls * self.reference[:, 2]
        y = self.translation[:, 1] + self.reference[:, 1]
        z = self.translation[:, 2] + dz + ls * self.reference[:, 0] + lc * self.reference[:, 2]
        points = np.stack((self.translation[:, 0] + self.mirror * x, ch * y - sh * z, sh * y + ch * z), axis=-1)
        return self.shoulder + self.sign * points, valid

    def inverse(self, target: np.ndarray):
        v = (target - self.shoulder) * self.sign
        y = self.translation[:, 1] + self.reference[:, 1]
        zz = v[..., 1] ** 2 + v[..., 2] ** 2 - y * y
        z = -np.sqrt(np.maximum(zz, 0.0))
        norm = np.maximum(v[..., 1] ** 2 + v[..., 2] ** 2, 1e-8)
        hc = (y * v[..., 1] + z * v[..., 2]) / norm
        hs = (y * v[..., 2] - z * v[..., 1]) / norm
        x = (v[..., 0] - self.translation[:, 0]) * self.mirror - self.O[0]
        z = z - self.translation[:, 2] - self.O[1]
        along, height, valid = self._circle(x * x + z * z, self.A, self.length)
        ax = self.O[0] + along * x - height * z
        az = self.O[1] + along * z + height * x
        bx = self.O[0] + along * x + height * z
        bz = self.O[1] + along * z - height * x
        first = (ax - self.dx0) ** 2 + (az - self.dz0) ** 2 <= (bx - self.dx0) ** 2 + (bz - self.dz0) ** 2
        dx = np.where(first, ax, bx)
        dz = np.where(first, az, bz)
        lx = x + self.O[0] - dx
        lz = z + self.O[1] - dz
        lc = (lx * self.reference[:, 0] + lz * self.reference[:, 2]) / self.length2
        ls = (lz * self.reference[:, 0] - lx * self.reference[:, 2]) / self.length2
        bc = self.cb0 * lc - self.sb0 * ls
        bs = self.sb0 * lc + self.cb0 * ls
        ex = dx + self.b * bc
        ez = dz + self.b * bs
        cx = ex - self.C[0]
        cz = ez - self.C[1]
        ca, cht, crank_ok = self._circle(cx * cx + cz * cz, self.r, self.L)
        px0 = self.C[0] + ca * cx + cht * cz
        pz0 = self.C[1] + ca * cz - cht * cx
        ang0 = self._wrap(np.arctan2(pz0 - self.C[1], px0 - self.C[0]) - self.t0)
        ok0 = ((cx * (pz0 - self.C[1]) - cz * (px0 - self.C[0])) * self.crank_branch > 0.0) & (
            ((px0 - dx) * (ez - dz) - (pz0 - dz) * (ex - dx)) * self.branch >= 0.0
        )
        px1 = self.C[0] + ca * cx - cht * cz
        pz1 = self.C[1] + ca * cz + cht * cx
        ang1 = self._wrap(np.arctan2(pz1 - self.C[1], px1 - self.C[0]) - self.t0)
        ok1 = ((cx * (pz1 - self.C[1]) - cz * (px1 - self.C[0])) * self.crank_branch > 0.0) & (
            ((px1 - dx) * (ez - dz) - (pz1 - dz) * (ex - dx)) * self.branch >= 0.0
        )
        d0 = np.abs(self._wrap(ang0 - self.q0[:, 2]))
        d1 = np.abs(self._wrap(ang1 - self.q0[:, 2]))
        choose = ok0 & (~ok1 | (d0 <= d1))
        theta = np.where(choose, ang0, ang1)
        q = np.stack((np.arctan2(hs, hc), self._wrap(np.arctan2(dz - self.O[1], dx - self.O[0]) - self.a0), theta), axis=-1)
        return q, valid & crank_ok & (zz >= 0.0) & (ok0 | ok1)

    def bounded(self, q_in: np.ndarray, max_iters: int = 8):
        outside = np.any((q_in < self.low) | (q_in > self.high), axis=-1)
        if not np.any(outside):
            _, valid = self.forward(q_in)
            return q_in.copy(), valid
        q = np.clip(q_in, self.low, self.high)
        if max_iters <= 0:
            _, valid = self.forward(q)
            return q, valid
        target, _ = self.forward(q_in)
        probe_step = math.pi / 18000.0
        shape = (8,) + (1,) * (q.ndim - 1) + (1,)
        fracs = self.projection_fractions.reshape(shape)
        active = outside.copy()
        for _ in range(max_iters):
            position, valid = self.forward(q)
            error = target - position
            cost = np.sum(error * error, axis=-1)
            if not np.any(active & (cost >= 1e-8)):
                break
            jac = []
            derivative_ok = valid
            for j in (1, 2):
                step = np.where(q[..., j] + probe_step <= self.high[:, j], probe_step, -probe_step)
                probe = q.copy()
                probe[..., j] += step
                value, okay = self.forward(probe)
                jac.append((value - position) / step[..., None])
                derivative_ok = derivative_ok & okay & (q[..., j] + step >= self.low[:, j])
            ja, jb = jac
            a = np.sum(ja * ja, axis=-1)
            b_dot = np.sum(ja * jb, axis=-1)
            d = np.sum(jb * jb, axis=-1)
            e = np.sum(ja * error, axis=-1)
            f = np.sum(jb * error, axis=-1)
            det = a * d - b_dot * b_dot
            det_safe = np.maximum(det, 1e-12)
            a_safe = np.maximum(a, 1e-12)
            d_safe = np.maximum(d, 1e-12)
            sa = np.where(det > 1e-12, (d * e - b_dot * f) / det_safe, e / a_safe)
            sb = np.where(det > 1e-12, (a * f - b_dot * e) / det_safe, f / d_safe)
            ba = ((q[..., 1] <= self.low[:, 1]) & (sa < 0.0)) | ((q[..., 1] >= self.high[:, 1]) & (sa > 0.0))
            sa = np.where(ba, 0.0, sa)
            sb = np.where(ba, f / d_safe, sb)
            bb = ((q[..., 2] <= self.low[:, 2]) & (sb < 0.0)) | ((q[..., 2] >= self.high[:, 2]) & (sb > 0.0))
            sb = np.where(bb, 0.0, sb)
            sa = np.where(bb, e / a_safe, sa)
            delta = np.stack((np.zeros_like(sa), sa, sb), axis=-1)
            probes = np.clip(q[None, ...] + fracs * delta[None, ...], self.low, self.high)
            points, good = self.forward(probes)
            better = good & (np.sum((target[None, ...] - points) ** 2, axis=-1) < cost[None, ...])
            index = np.argmax(better, axis=0)
            selected = np.take_along_axis(probes, index[None, ..., None], axis=0)[0]
            update = active & derivative_ok & (cost >= 1e-8) & np.any(better, axis=0)
            if not np.any(update):
                break
            q = np.where(update[..., None], selected, q)
            active = update
        _, valid = self.forward(q)
        return q, valid

    def pwm(self, q: np.ndarray):
        q43 = q.reshape(-1, 4, 3)
        pulse = np.floor(self.pulse_home + (np.rad2deg(q43) - self.home) * self.pulse_scale + 0.5)
        width = np.floor(pulse / self.tick_us + 0.5) * self.tick_us
        physical = np.deg2rad(self.home + (width - self.pulse_home) / self.pulse_scale)
        return q43.reshape(-1, 12), physical.reshape(-1, 12)

    def _pulse_valid(self, q: np.ndarray) -> np.ndarray:
        pulse = np.floor(self.pulse_home + (np.rad2deg(q) - self.home) * self.pulse_scale + 0.5)
        return np.all((pulse[..., 1:] >= 300.0) & (pulse[..., 1:] <= 2950.0), axis=-1) & np.all(
            (pulse >= 1.0) & (pulse <= 65535.0), axis=-1
        )

    def continuous_decode_rad(
        self,
        actions_np: np.ndarray,
        grid_steps: int = 49,
        sub_steps: int = 13,
        bounded_iters: int = 4,
    ) -> np.ndarray:
        act = np.asarray(actions_np, dtype=np.float64).reshape(-1, 4, 3)
        bsz = act.shape[0]
        scale43 = self.scale.reshape(1, 1, 1, 3)
        s_lin = np.linspace(0.0, 1.0, grid_steps, dtype=np.float64)
        s_grid = np.broadcast_to(s_lin.reshape(1, grid_steps, 1), (bsz, grid_steps, 4))

        # 1. Closed-form geometric connectivity along ray (zero iterative Gauss-Newton calls on grid)
        target_grid = self.origin.reshape(1, 1, 4, 3) + act[:, None, :, :] * scale43 * s_grid[..., None]
        q_grid, geom_ok = self.inverse(target_grid)
        step_smooth = np.amax(np.abs(q_grid[:, 1:] - q_grid[:, :-1]), axis=-1) <= math.radians(18.0)
        geom_conn = geom_ok.copy()
        geom_conn[:, 0, :] = True
        geom_conn[:, 1:, :] &= step_smooth
        geom_conn = np.cumprod(geom_conn, axis=1).astype(bool)

        idx_lo = np.sum(geom_conn, axis=1, dtype=np.int64) - 1
        all_geom_ok = idx_lo == (grid_steps - 1)
        q_geom = np.take_along_axis(q_grid, idx_lo[:, None, :, None], axis=1)[:, 0, :, :]

        if not np.all(all_geom_ok) and sub_steps > 2:
            s_lo = s_lin[idx_lo]
            s_hi = s_lin[np.minimum(idx_lo + 1, grid_steps - 1)]
            u_sub = np.linspace(0.0, 1.0, sub_steps, dtype=np.float64)[1:-1]
            s_sub = s_lo[:, None, :] + u_sub.reshape(1, -1, 1) * (s_hi - s_lo)[:, None, :]
            target_sub = self.origin.reshape(1, 1, 4, 3) + act[:, None, :, :] * scale43 * s_sub[..., None]
            q_sub, ok_sub = self.inverse(target_sub)
            q_chain = np.concatenate([q_geom[:, None, :, :], q_sub], axis=1)
            sub_smooth = np.amax(np.abs(q_chain[:, 1:] - q_chain[:, :-1]), axis=-1) <= math.radians(12.0)
            sub_conn = np.cumprod((~all_geom_ok)[:, None, :] & ok_sub & sub_smooth, axis=1).astype(bool)
            sub_idx = np.sum(sub_conn, axis=1, dtype=np.int64)
            q_geom = np.take_along_axis(q_chain, sub_idx[:, None, :, None], axis=1)[:, 0, :, :]

        # 2. Single electrical-stop projection at the connected geometric endpoint (at most 1 bounded call)
        inb = np.all((q_geom >= self.low) & (q_geom <= self.high), axis=-1)
        if not np.all(inb):
            proj, pok = self.bounded(q_geom, max_iters=bounded_iters)
            q_cand = np.where(inb[..., None], q_geom, proj)
            cand_ok = np.where(inb, True, pok) & self._pulse_valid(q_cand)
        else:
            q_cand = q_geom
            cand_ok = self._pulse_valid(q_cand)

        # If a high-Z front-paw target (>42 mm) had its straight chord from origin pierce the inner 2-link hole,
        # solve the direct outer 4-bar arc endpoint so host/MuJoCo tracking reaches full z <= 90 mm height.
        target_end = target_grid[:, -1, :, :]
        high_front = (~all_geom_ok[:, 2:4]) & (target_end[:, 2:4, 2] > 42.0)
        if np.any(high_front):
            hi_rows = np.where(np.any(high_front, axis=1))[0]
            q_hi_f, ok_hi_f = _solve_elevated_front_legs_fast(self, target_end[hi_rows])
            for loc_i, r_i in enumerate(hi_rows):
                for f_off, li in enumerate((2, 3)):
                    if high_front[r_i, f_off] and ok_hi_f[loc_i, f_off]:
                        q_cand[r_i, li] = q_hi_f[loc_i, f_off]
                        cand_ok[r_i, li] = True

        if np.all(cand_ok):
            return q_cand.reshape(bsz, 12)

        # Fallback for any extreme leg where boundary projection violated pulse bounds: last strictly in-bounds ray point
        strict_ok = geom_conn & np.all((q_grid >= self.low) & (q_grid <= self.high), axis=-1) & self._pulse_valid(q_grid)
        strict_ok[:, 0, :] = True
        strict_conn = np.cumprod(strict_ok, axis=1).astype(bool)
        s_idx = np.sum(strict_conn, axis=1, dtype=np.int64) - 1
        q_strict = np.take_along_axis(q_grid, s_idx[:, None, :, None], axis=1)[:, 0, :, :]
        return np.where(cand_ok[..., None], q_cand, q_strict).reshape(bsz, 12)


def _fast_numpy_body(body) -> _FastNumPyBody:
    cached = getattr(body, "_np_fast", None)
    if cached is None:
        cached = _FastNumPyBody(body)
        for anchor in (STAND_ANGLES_DEG, SIT_ANGLES_DEG, CROUCH_ANGLES_DEG, REST_ANGLES_DEG, LAY_DOWN_ANGLES_DEG):
            _anchor_state_fast(cached, anchor)
        setattr(body, "_np_fast", cached)
    return cached


class PoseManifold:
    """Exact V2 four-bar closed-chain manifold and foot-offset encoder."""

    def __init__(self, env_config_path: str | Path = DEFAULT_ENV_JSON, *, device: str = "cpu"):
        _ensure_native_library()
        from gateway.neural_gait.tensor_body import TensorBody

        raw_cfg = json.loads(Path(env_config_path).read_text())
        self.env_config = SimpleNamespace(
            **{
                **raw_cfg,
                "foot_action_scale_mm": list(POSE_FOOT_SCALE_MM),
                "control_hz": 50,
                "physics_hz": 500,
            }
        )
        self.geometry = json.loads(GEOMETRY_PATH.read_text())
        self.device = device
        self.body = TensorBody(self.geometry, self.env_config, device=device)
        self._apply_calibrated_carrier_floor(self.body)
        self._cal_cache: dict[tuple, object] = {
            self._calibration_key(self.env_config.robot["calibration"]): self.body
        }
        self.reference_joint_deg = list(self.env_config.reference_joint_deg)
        self.geometry_id = json.loads(
            (ROOT / "Slave/software/models/v2-12servo/motions/walk/manifest.json").read_text()
        )["geometry_id"]
        _valid_face_set()
        fb0 = _fast_numpy_body(self.body)
        compile_freestyle_dsl("lean dz=-4 spd=70; paw fr z=60 spd=70", {"pose_deg": list(STAND_ANGLES_DEG)}, self)
        if hasattr(fb0, "_lean_deg_cache"):
            fb0._lean_deg_cache.clear()

    CARRIER_HOME_MARGIN_DEG = 3.0
    # Measured V2 chassis shoulder mechanical travel envelope (deg, outward < 0 < inward)
    # with ~3 deg safety margin inside physical hard stops (RL/RR: -31.5..+13.5 deg from 1650 us;
    # FL: -45..+27 deg; FR: -54..+36 deg).
    SHOULDER_MECHANICAL_LIMITS_DEG = (
        (-28.0, 10.0),  # rear_left
        (-28.0, 10.0),  # rear_right
        (-30.0, 20.0),  # front_left
        (-30.0, 20.0),  # front_right
    )

    @classmethod
    def _apply_calibrated_carrier_floor(cls, body) -> None:
        """Keep carriers inside calibrated home (+3 deg) and shoulders inside mechanical chassis stops.

        Prevents 2950 us pulse limits from driving inverted carriers past their 4th-wire
        calibration ceiling (`above_calibration`) and prevents shoulders from commanding
        into rear/front chassis hard stops (`servo_stall: no_position_progress`).
        """
        floor_rad = (body.home[:, 1] + cls.CARRIER_HOME_MARGIN_DEG) * (math.pi / 180.0)
        body.low[:, 1] = torch.maximum(body.low[:, 1], floor_rad)
        sh_lo = torch.tensor(
            [lo for lo, _ in cls.SHOULDER_MECHANICAL_LIMITS_DEG],
            dtype=body.low.dtype,
            device=body.low.device,
        ) * (math.pi / 180.0)
        sh_hi = torch.tensor(
            [hi for _, hi in cls.SHOULDER_MECHANICAL_LIMITS_DEG],
            dtype=body.high.dtype,
            device=body.high.device,
        ) * (math.pi / 180.0)
        body.low[:, 0] = torch.maximum(body.low[:, 0], sh_lo)
        body.high[:, 0] = torch.minimum(body.high[:, 0], sh_hi)

    @staticmethod
    def _calibration_key(cal_joints: list[dict]) -> tuple:
        ordered = sorted(cal_joints, key=lambda j: int(j["id"]))
        return tuple(
            (
                int(j["id"]),
                int(round(float(j["home_cd"]))),
                int(round(float(j["home_us"]))),
                round(float(j["us_per_degree"]), 5),
                bool(j["invert"]),
            )
            for j in ordered
        )

    def body_for_calibration(self, cal_joints: list[dict] | None):
        """Return a cached TensorBody matching the robot's live electrical calibration."""
        if not cal_joints or len(cal_joints) != 12:
            return self.body
        key = self._calibration_key(cal_joints)
        cached = self._cal_cache.get(key)
        if cached is not None:
            return cached
        from gateway.neural_gait.tensor_body import TensorBody

        cfg_dict = dict(vars(self.env_config))
        cfg_dict["robot"] = {**dict(self.env_config.robot), "calibration": [dict(j) for j in cal_joints]}
        try:
            live_body = TensorBody(self.geometry, SimpleNamespace(**cfg_dict), device=self.device)
            self._apply_calibrated_carrier_floor(live_body)
        except Exception:
            live_body = self.body
        self._cal_cache[key] = live_body
        return live_body

    def continuous_decode_rad(
        self,
        actions: torch.Tensor,
        *,
        body=None,
        grid_steps: int = 65,
        sub_steps: int = 17,
    ) -> torch.Tensor:
        """Continuously project `origin + s * act * scale` onto the connected feasible manifold from s=0.

        Eliminates P4 `2^-k` binary-halving discontinuities (1.0 -> 0.5 -> 0.25 = 25 deg jumps)
        and hip-cylinder (`zz < 0`) topological branch flips while preserving 100% reachable travel.
        """
        b = self.body if body is None else body
        if b.O.device.type == "cpu":
            fb = _fast_numpy_body(b)
            act_np = actions.detach().cpu().numpy() if isinstance(actions, torch.Tensor) else np.asarray(actions)
            out_np = fb.continuous_decode_rad(act_np, grid_steps=grid_steps, sub_steps=sub_steps)
            return torch.from_numpy(out_np).to(dtype=b.O.dtype, device=b.O.device)

        act = actions.to(dtype=b.O.dtype, device=b.device).reshape(-1, 4, 3)
        bsz = act.shape[0]
        scale43 = b.scale.reshape(1, 1, 1, 3)

        def eval_grid(s_grid: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
            target = b.origin.reshape(1, 1, 4, 3) + act.unsqueeze(1) * scale43 * s_grid.unsqueeze(-1)
            q, valid = b.inverse(target)
            inb = ((q >= b.low) & (q <= b.high)).all(-1)
            if bool((valid & (~inb)).any()):
                proj, pok = b.bounded(q)
                q = torch.where(inb.unsqueeze(-1), q, proj)
                valid = valid & torch.where(inb, True, pok)
            pulse = torch.floor(b.pulse_home + (torch.rad2deg(q) - b.home) * b.pulse_scale + 0.5)
            valid = valid & ((pulse[..., 1:] >= 300) & (pulse[..., 1:] <= 2950)).all(-1)
            valid = valid & ((pulse >= 1) & (pulse <= 65535)).all(-1)
            return q, valid

        s_lin = torch.linspace(0.0, 1.0, grid_steps, dtype=b.O.dtype, device=b.device)
        s_grid = s_lin.reshape(1, grid_steps, 1).expand(bsz, grid_steps, 4)
        q_grid, valid_grid = eval_grid(s_grid)
        step_smooth = (q_grid[:, 1:] - q_grid[:, :-1]).abs().amax(dim=-1) <= math.radians(24.0)
        valid_conn = valid_grid.clone()
        valid_conn[:, 0, :] = True
        valid_conn[:, 1:, :] = valid_conn[:, 1:, :] & step_smooth
        valid_conn = valid_conn.cumprod(dim=1).to(torch.bool)

        idx_lo = valid_conn.to(torch.int64).sum(dim=1) - 1
        all_ok = idx_lo == (grid_steps - 1)
        q_lo = torch.gather(q_grid, 1, idx_lo[:, None, :, None].expand(bsz, 1, 4, 3)).squeeze(1)
        if bool(all_ok.all()):
            return q_lo.reshape(bsz, 12)

        s_lo = s_lin[idx_lo]
        s_hi = s_lin[(idx_lo + 1).clamp(max=grid_steps - 1)]
        u_sub = torch.linspace(0.0, 1.0, sub_steps, dtype=b.O.dtype, device=b.device)[1:-1]
        s_sub = s_lo.unsqueeze(1) + u_sub.reshape(1, -1, 1) * (s_hi - s_lo).unsqueeze(1)
        q_sub, ok_sub = eval_grid(s_sub)
        q_chain = torch.cat([q_lo.unsqueeze(1), q_sub], dim=1)
        sub_smooth = (q_chain[:, 1:] - q_chain[:, :-1]).abs().amax(dim=-1) <= math.radians(16.0)
        sub_conn = ((~all_ok).unsqueeze(1) & ok_sub & sub_smooth).cumprod(dim=1).to(torch.bool)
        sub_idx = sub_conn.to(torch.int64).sum(dim=1)
        best_q = torch.gather(q_chain, 1, sub_idx[:, None, :, None].expand(bsz, 1, 4, 3)).squeeze(1)
        return best_q.reshape(bsz, 12)

    def step_host_command(
        self,
        actions,
        prev_q_rad: torch.Tensor,
        *,
        speed_scale: float = 1.0,
        body=None,
    ) -> tuple[torch.Tensor, list[float], list[float]]:
        """Decode policy actions smoothly on the closed four-bar manifold at physical motor speed.

        Returns `(next_q_rad [1,12], applied_action [12], feet_mm [12])` where `feet_mm` is
        guaranteed valid at `fraction = 1.0` on the P4's `ainekio_v2_nominal_foot_pose`.
        """
        b = self.body if body is None else body
        no_load_deg_s = float(getattr(self.env_config, "motor_no_load_speed_deg_s", 545.4545454545455))
        max_travel = math.radians(no_load_deg_s * max(0.20, min(1.0, float(speed_scale)))) / 50.0

        if b.O.device.type == "cpu":
            fb = _fast_numpy_body(b)
            act_np = actions.detach().cpu().numpy() if isinstance(actions, torch.Tensor) else np.asarray(actions, dtype=np.float64)
            goal = fb.continuous_decode_rad(act_np).reshape(1, 4, 3)
            prev = (
                prev_q_rad.detach().cpu().numpy() if isinstance(prev_q_rad, torch.Tensor) else np.asarray(prev_q_rad, dtype=np.float64)
            ).reshape(1, 4, 3)
            delta = goal - prev
            leg_max = np.maximum(np.amax(np.abs(delta), axis=-1, keepdims=True), 1e-12)
            u = np.minimum(max_travel / leg_max, 1.0)
            cand = prev + u * delta
            q_b, closed = fb.bounded(cand, max_iters=4)
            pulse = np.floor(fb.pulse_home + (np.rad2deg(q_b) - fb.home) * fb.pulse_scale + 0.5)
            pulse_ok = np.all((pulse[..., 1:] >= 300.0) & (pulse[..., 1:] <= 2950.0), axis=-1) & np.all(
                (pulse >= 1.0) & (pulse <= 65535.0), axis=-1
            )
            ok = closed & pulse_ok
            if not np.all(ok):
                # Straight-line chord in (carrier, crank) crossed the concave 4-bar toggle boundary
                # (e.g. returning from [0, 118, 55] deg overhead stretch): step along the closed foot-space manifold.
                pts_prev, _ = fb.forward(prev)
                pts_goal, _ = fb.forward(goal)
                act_prev = (pts_prev - fb.origin[None, ...]) / fb.scale.reshape(1, 1, 3)
                act_goal = (pts_goal - fb.origin[None, ...]) / fb.scale.reshape(1, 1, 3)
                alphas = np.geomspace(0.001, 1.0, 24, dtype=np.float64)
                probe_acts = act_prev[None, ...] + alphas[:, None, None, None] * (act_goal - act_prev)[None, ...]
                bsz = prev.shape[0]
                q_probes = fb.continuous_decode_rad(
                    probe_acts.reshape(24 * bsz, 12), grid_steps=25, sub_steps=7, bounded_iters=3
                ).reshape(24, bsz, 4, 3)
                p_ok = fb.forward(q_probes)[1] & fb._pulse_valid(q_probes)
                step_sz = np.amax(np.abs(q_probes - prev[None, ...]), axis=-1)
                within = p_ok & (step_sz <= max_travel * 1.15) & (step_sz > 1e-5)
                for b_idx in range(bsz):
                    for l_idx in range(4):
                        if not ok[b_idx, l_idx]:
                            valid_k = np.where(within[:, b_idx, l_idx])[0]
                            if len(valid_k) > 0:
                                q_b[b_idx, l_idx] = q_probes[valid_k[-1], b_idx, l_idx]
                                ok[b_idx, l_idx] = True
                            else:
                                any_k = np.where(p_ok[:, b_idx, l_idx] & (step_sz[:, b_idx, l_idx] > 1e-5))[0]
                                if len(any_k) > 0:
                                    q_b[b_idx, l_idx] = q_probes[any_k[0], b_idx, l_idx]
                                    ok[b_idx, l_idx] = True
            q_sel = np.where(ok[..., None], q_b, prev)
            q_log, _ = fb.pwm(q_sel)
            pts, _ = fb.forward(q_log.reshape(1, 4, 3))
            feet_mm = (pts - fb.origin[None, ...]).reshape(12)
            applied_act = np.clip(feet_mm / np.tile(fb.scale, 4), -1.0, 1.0)
            return (
                torch.from_numpy(q_log.reshape(1, 12)).to(dtype=b.O.dtype, device=b.O.device),
                applied_act.tolist(),
                feet_mm.tolist(),
            )

        act_t = torch.as_tensor(actions, dtype=b.O.dtype, device=b.device).reshape(1, 12)
        goal = self.continuous_decode_rad(act_t, body=b).reshape(1, 4, 3)
        prev = prev_q_rad.to(dtype=b.O.dtype, device=b.device).reshape(1, 4, 3)
        delta = goal - prev
        leg_max = delta.abs().amax(dim=-1, keepdim=True).clamp_min(1e-12)
        u = (max_travel / leg_max).clamp(max=1.0)
        cand = prev + u * delta
        q_b, closed = b.bounded(cand)
        pulse = torch.floor(b.pulse_home + (torch.rad2deg(q_b) - b.home) * b.pulse_scale + 0.5)
        pulse_ok = ((pulse[..., 1:] >= 300) & (pulse[..., 1:] <= 2950)).all(-1) & (
            (pulse >= 1) & (pulse <= 65535)
        ).all(-1)
        ok = closed & pulse_ok
        if not bool(ok.all()):
            pts_prev, _ = b.forward(prev)
            pts_goal, _ = b.forward(goal)
            act_prev = (pts_prev - b.origin.unsqueeze(0)) / b.scale.reshape(1, 1, 3)
            act_goal = (pts_goal - b.origin.unsqueeze(0)) / b.scale.reshape(1, 1, 3)
            alphas = torch.logspace(-3.0, 0.0, 24, dtype=b.O.dtype, device=b.device)
            probe_acts = act_prev.unsqueeze(0) + alphas.reshape(24, 1, 1, 1) * (act_goal - act_prev).unsqueeze(0)
            q_probes = self.continuous_decode_rad(probe_acts.reshape(24, 12), body=b).reshape(24, 1, 4, 3)
            _, p_closed = b.forward(q_probes)
            p_pulse = torch.floor(b.pulse_home + (torch.rad2deg(q_probes) - b.home) * b.pulse_scale + 0.5)
            p_ok = (
                p_closed
                & ((p_pulse[..., 1:] >= 300) & (p_pulse[..., 1:] <= 2950)).all(-1)
                & ((p_pulse >= 1) & (p_pulse <= 65535)).all(-1)
            )
            step_sz = (q_probes - prev.unsqueeze(0)).abs().amax(dim=-1)
            within = p_ok & (step_sz <= max_travel * 1.15) & (step_sz > 1e-5)
            for l_idx in range(4):
                if not bool(ok[0, l_idx]):
                    valid_k = torch.nonzero(within[:, 0, l_idx], as_tuple=False).flatten()
                    if valid_k.numel() > 0:
                        q_b[0, l_idx] = q_probes[valid_k[-1], 0, l_idx]
                        ok[0, l_idx] = True
                    else:
                        any_k = torch.nonzero(p_ok[:, 0, l_idx] & (step_sz[:, 0, l_idx] > 1e-5), as_tuple=False).flatten()
                        if any_k.numel() > 0:
                            q_b[0, l_idx] = q_probes[any_k[0], 0, l_idx]
                            ok[0, l_idx] = True
        q_sel = torch.where(ok.unsqueeze(-1), q_b, prev)
        q_log, _ = b.pwm(q_sel)
        pts, _ = b.forward(q_log.reshape(1, 4, 3))
        feet_mm = (pts - b.origin.unsqueeze(0)).reshape(12)
        applied_act = (feet_mm / b.scale.repeat(4)).clamp(-1.0, 1.0)
        return q_log.reshape(1, 12), applied_act.cpu().tolist(), feet_mm.cpu().tolist()

    def project_batch_rad(self, q_rad: torch.Tensor, *, body=None) -> tuple[torch.Tensor, torch.Tensor]:
        """Project (N, 12) rad onto closed four-bar + pulse bounds; return (q_bounded_rad, foot_norm)."""
        b = self.body if body is None else body
        orig_shape = q_rad.shape
        q43 = q_rad.to(dtype=torch.float64, device=b.device).reshape(-1, 4, 3)
        # First clamp to calibrated electrical limits, then run Gauss-Newton closure
        q_clamped = q43.clamp(b.low, b.high)
        # Shoulder limits from target_limits_deg
        lims = (
            torch.tensor(self.env_config.target_limits_deg, dtype=torch.float64, device=b.device)
            .reshape(4, 3, 2)
            * (math.pi / 180.0)
        )
        q_clamped = torch.maximum(torch.minimum(q_clamped, lims[..., 1]), lims[..., 0])
        q_b, valid = b.bounded(q_clamped)
        pts, fvalid = b.forward(q_b)
        ok = valid & fvalid
        if not bool(ok.all()):
            q_fallback = b.q0.unsqueeze(0).expand_as(q_b)
            q_b = torch.where(ok.unsqueeze(-1), q_b, q_fallback)
            pts, _ = b.forward(q_b)
        foot_norm = ((pts - b.origin) / b.scale).clamp(-1.0, 1.0)
        q_consistent = self.continuous_decode_rad(foot_norm.reshape(-1, 12), body=b).reshape(-1, 4, 3)
        pts_c, _ = b.forward(q_consistent)
        foot_norm_c = ((pts_c - b.origin) / b.scale).clamp(-1.0, 1.0)
        return (
            q_consistent.reshape(orig_shape).to(dtype=torch.float32),
            foot_norm_c.reshape(*orig_shape[:-1], 12).to(dtype=torch.float32),
        )

    def project_angles_deg(self, angles_deg, *, body=None) -> tuple[list[float], list[float]]:
        b = self.body if body is None else body
        if b.O.device.type == "cpu":
            fb = _fast_numpy_body(b)
            lims = getattr(fb, "_target_lims_rad", None)
            if lims is None:
                lims = np.deg2rad(np.asarray(self.env_config.target_limits_deg, dtype=np.float64).reshape(4, 3, 2))
                setattr(fb, "_target_lims_rad", lims)
            q_in = np.deg2rad(np.asarray(angles_deg, dtype=np.float64).reshape(1, 4, 3))
            q_clamped = np.clip(q_in, np.maximum(fb.low, lims[..., 0])[None, ...], np.minimum(fb.high, lims[..., 1])[None, ...])
            q_b, valid = fb.bounded(q_clamped, max_iters=6)
            pts, fvalid = fb.forward(q_b)
            ok = valid & fvalid & fb._pulse_valid(q_b)
            if np.all(ok):
                foot_norm_b = np.clip((pts - fb.origin[None, ...]) / fb.scale[None, ...], -1.0, 1.0).reshape(12)
                return np.rad2deg(q_b.reshape(12)).tolist(), foot_norm_b.tolist()
            if not np.all(valid & fvalid):
                q_b = np.where((valid & fvalid)[..., None], q_b, fb.q0[None, ...])
                pts, _ = fb.forward(q_b)
            foot_norm = np.clip((pts - fb.origin[None, ...]) / fb.scale[None, ...], -1.0, 1.0)
            clamped_pts = fb.origin[None, ...] + foot_norm * fb.scale[None, ...]
            q_c = _decode_local_feet_batch_fast(fb, clamped_pts, q_b[0]).reshape(1, 4, 3)
            q_c = np.where(ok[..., None], q_b, q_c)
            pts_c, _ = fb.forward(q_c)
            foot_norm_c = np.clip((pts_c - fb.origin[None, ...]) / fb.scale[None, ...], -1.0, 1.0).reshape(12)
            return np.rad2deg(q_c.reshape(12)).tolist(), foot_norm_c.tolist()
        q = torch.tensor(angles_deg, dtype=torch.float64, device=b.device).reshape(1, 12) * (math.pi / 180.0)
        q_rad, foot_norm = self.project_batch_rad(q, body=b)
        deg = (q_rad[0] * (180.0 / math.pi)).cpu().tolist()
        return deg, foot_norm[0].cpu().tolist()

    def infer_leg_support(self, bounded_deg) -> list[float]:
        """Determine [rl, rr, fl, fr] support hints (1.0=stance, 0.0=free/lifted leg)."""
        if self.body.O.device.type == "cpu":
            fb = _fast_numpy_body(self.body)
            q = np.deg2rad(np.asarray(bounded_deg, dtype=np.float64).reshape(1, 4, 3))
            pts, _ = fb.forward(q)
            z_mm = pts[0, :, 2].tolist()
        else:
            q = (
                torch.tensor(bounded_deg, dtype=torch.float64, device=self.device).reshape(1, 4, 3)
                * (math.pi / 180.0)
            )
            pts, _ = self.body.forward(q)
            z_mm = pts[0, :, 2].cpu().tolist()
        min_z = min(z_mm)
        max_z = max(z_mm)
        if max_z - min_z <= 8.0:
            return [1.0, 1.0, 1.0, 1.0]
        support = [0.0 if (z - min_z) > 10.0 else 1.0 for z in z_mm]
        # Never mark all 4 legs unsupported; keep lowest leg(s) as stance reference
        if sum(support) == 0.0:
            return [1.0, 1.0, 1.0, 1.0]
        return support

    def resolve_spatial_deg(self, action: dict, current_deg: list[float]) -> list[float]:
        """Resolve `body` or `feet` relative to `current_deg`, preserving unmentioned legs on `feet`."""
        args = action["arguments"]
        op_name = action["name"]
        seed_proj_deg, _ = self.project_angles_deg(list(current_deg))
        q_seed = (
            torch.tensor(seed_proj_deg, dtype=torch.float64, device=self.device).reshape(4, 3)
            * (math.pi / 180.0)
        )
        feet_mm, _ = self.body.forward(q_seed)  # (4, 3) in body frame (mm)

        legs = args.get("legs") or []
        offsets = args.get("offsets_mm") if op_name == "feet" else (args.get("foot_offsets_mm") or [])
        delta_map = {leg: np.asarray(off, dtype=np.float64) for leg, off in zip(legs, offsets)}

        trans = np.asarray(args.get("translation_mm", [0.0, 0.0, 0.0]), dtype=np.float64)
        rx, ry, rz = np.deg2rad(args.get("rotation_deg", [0.0, 0.0, 0.0]))
        cx, sx = math.cos(rx), math.sin(rx)
        cy, sy = math.cos(ry), math.sin(ry)
        cz, sz = math.cos(rz), math.sin(rz)
        rot = np.array(
            [
                [cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx],
                [sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx],
                [-sy, cy * sx, cy * cx],
            ],
            dtype=np.float64,
        )

        pivot = np.asarray(
            self.geometry.get("continuous_walk", {}).get("body_rotation_pivot_mm", [0.0, 0.0, 65.0]),
            dtype=np.float64,
        )
        desired_feet = np.zeros((4, 3), dtype=np.float64)
        feet_np = feet_mm.cpu().numpy()
        for idx, leg in enumerate(CAD_LEG_ORDER):
            world_foot = feet_np[idx] + delta_map.get(leg, np.zeros(3, dtype=np.float64))
            if op_name == "body":
                # Body translates by `trans` and rotates by `rot` around `pivot` ([0, 0, 65] mm)
                # while stance feet stay planted (`reference.py:53-54`):
                # world_foot = trans + pivot + rot @ (p_body - pivot)
                desired_feet[idx] = pivot + rot.T @ (world_foot - trans - pivot)
            else:
                desired_feet[idx] = world_foot

        desired_t = torch.tensor(desired_feet, dtype=torch.float64, device=self.device)
        norm_act = ((desired_t - self.body.origin) / self.body.scale).clamp(-1.0, 1.0).reshape(1, 12)
        q_dec = self.continuous_decode_rad(norm_act).reshape(1, 12)
        decoded_deg = (q_dec[0] * (180.0 / math.pi)).cpu().tolist()
        if op_name == "feet":
            out_deg = list(seed_proj_deg)
            for idx, leg in enumerate(CAD_LEG_ORDER):
                if leg in delta_map:
                    out_deg[idx * 3 : idx * 3 + 3] = decoded_deg[idx * 3 : idx * 3 + 3]
            return out_deg
        return decoded_deg


def _is_nonstanding_posture(deg: list[float]) -> bool:
    """Return True when any leg is crouched/folded/lifted away from nominal standing."""
    for leg_idx in range(4):
        sh = deg[leg_idx * 3 + 0]
        ca = deg[leg_idx * 3 + 1]
        cr = deg[leg_idx * 3 + 2]
        if (
            abs(sh - STAND_ANGLES_DEG[leg_idx * 3 + 0]) > 20.0
            or abs(ca - STAND_ANGLES_DEG[leg_idx * 3 + 1]) > 18.0
            or abs(cr - STAND_ANGLES_DEG[leg_idx * 3 + 2]) > 18.0
        ):
            return True
    return False


def _is_stand_goal(deg: list[float], stand_ref_deg: list[float]) -> bool:
    """Return True when a 12-joint goal matches nominal standing within 1.5 deg."""
    return max(abs(a - b) for a, b in zip(deg, stand_ref_deg)) <= 1.5


def _stance_shoulder_delta_deg(start_deg: list[float], goal_deg: list[float], support: list[float]) -> float:
    """Largest shoulder excursion on grounded stance legs (used to budget adaptive micro-step time)."""
    best = 0.0
    for leg_idx in range(4):
        if support[leg_idx] >= 0.5:
            best = max(best, abs(goal_deg[leg_idx * 3] - start_deg[leg_idx * 3]))
    return best


def _pose_segment_duration_s(
    max_delta_deg: float,
    speed_scale: float,
    *,
    is_stand: bool = False,
    from_nonstanding: bool = False,
    stance_shoulder_delta_deg: float = 0.0,
) -> float:
    """Compute realistic closed-loop servo + policy settling budget (independent of 2000 deg/s NVS ramp)."""
    if from_nonstanding or (is_stand and max_delta_deg > 45.0):
        servo_travel_deg_s = max(55.0, 140.0 * speed_scale)
        return max(1.75, min(3.8, max_delta_deg / servo_travel_deg_s + 0.55))
    if stance_shoulder_delta_deg >= 12.0:
        servo_travel_deg_s = max(60.0, 165.0 * speed_scale)
        return max(1.20, min(3.5, max_delta_deg / servo_travel_deg_s + 0.55))
    servo_travel_deg_s = max(65.0, 240.0 * speed_scale)
    margin = 0.35 if is_stand else 0.22
    floor = 0.70 if is_stand else 0.32
    return max(floor, min(3.5, max_delta_deg / servo_travel_deg_s + margin))


def compile_goal_segments(
    program: list[dict],
    observation: dict,
    manifold: PoseManifold,
    *,
    live_body=None,
) -> list[dict]:
    """Convert a Freestyle/Library program into non-blocking 50 Hz goal segments."""
    b_proj = manifold.body if live_body is None else live_body
    joints_obs = observation.get("joints") or {}
    home_deg = [float((joints_obs.get(j) or {}).get("home_deg", STAND_ANGLES_DEG[i])) for i, j in enumerate(JOINTS)]
    raw_initial_deg = usable_joint_angles_deg(observation)
    cursor_deg, _ = manifold.project_angles_deg(raw_initial_deg, body=b_proj)
    stand_ref_deg, _ = manifold.project_angles_deg(STAND_ANGLES_DEG, body=b_proj)
    posture_initialized = False

    raw_segments: list[dict] = []
    for index, action in enumerate(program):
        name = action["name"]
        args = action.get("arguments") or {}
        if name == "face":
            raw_segments.append({"kind": "face", "index": index, "action": action, "expr": args["expr"]})
            continue
        if name == "hold":
            raw_segments.append({"kind": "hold", "index": index, "action": action, "seconds": float(args["seconds"])})
            continue
        if name in ("stop", "release"):
            raw_segments.append({"kind": name, "index": index, "action": action, "arguments": dict(args)})
            break
        if name == "gait":
            check_deg = list(raw_initial_deg) if not posture_initialized else list(cursor_deg)
            if classify_posture_stance(check_deg) != "stand" or not _is_stand_goal(check_deg, stand_ref_deg):
                from_nonstanding = (not posture_initialized) and _is_nonstanding_posture(raw_initial_deg)
                goal_deg, goal_foot_norm = manifold.project_angles_deg(STAND_ANGLES_DEG, body=b_proj)
                max_delta = max(abs(a - b) for a, b in zip(goal_deg, check_deg))
                gait_spd_scale = max(0.5, min(1.0, float(args.get("speed_pct", 70)) / 100.0))
                duration_s = _pose_segment_duration_s(
                    max_delta,
                    gait_spd_scale,
                    is_stand=True,
                    from_nonstanding=bool(from_nonstanding or _is_nonstanding_posture(check_deg)),
                    stance_shoulder_delta_deg=_stance_shoulder_delta_deg(
                        check_deg, goal_deg, [1.0, 1.0, 1.0, 1.0]
                    ),
                )
                raw_segments.append(
                    {
                        "kind": "pose_goal",
                        "index": index,
                        "action": {"name": "stand", "arguments": {}},
                        "start_deg": check_deg,
                        "goal_deg": goal_deg,
                        "goal_foot_norm": goal_foot_norm,
                        "leg_support": [1.0, 1.0, 1.0, 1.0],
                        "speed_scale": gait_spd_scale,
                        "duration_s": duration_s,
                        "is_stand": True,
                        "from_nonstanding": bool(from_nonstanding or _is_nonstanding_posture(check_deg) or max_delta > 45.0),
                        "via": False,
                    }
                )
            gait_seg: dict[str, object] = {
                "kind": "gait",
                "index": index,
                "action": action,
                "arguments": dict(args),
            }
            if action.get("turn_deg") is not None:
                gait_seg["turn_deg"] = float(action["turn_deg"])
            raw_segments.append(gait_seg)
            cursor_deg = list(stand_ref_deg)
            posture_initialized = True
            continue

        speed_pct = float(args.get("speed_pct", 70))
        speed_scale = max(0.15, min(1.0, speed_pct / 100.0))

        if name == "stand":
            physical_start_deg = list(raw_initial_deg) if not posture_initialized else list(cursor_deg)
            from_nonstanding = (not posture_initialized) and _is_nonstanding_posture(raw_initial_deg)
            goal_deg, goal_foot_norm = manifold.project_angles_deg(STAND_ANGLES_DEG, body=b_proj)
            max_delta = max(abs(a - b) for a, b in zip(goal_deg, physical_start_deg))
            duration_s = _pose_segment_duration_s(
                max_delta,
                speed_scale,
                is_stand=True,
                from_nonstanding=from_nonstanding,
                stance_shoulder_delta_deg=_stance_shoulder_delta_deg(
                    physical_start_deg, goal_deg, [1.0, 1.0, 1.0, 1.0]
                ),
            )
            raw_segments.append(
                {
                    "kind": "pose_goal",
                    "index": index,
                    "action": action,
                    "start_deg": physical_start_deg,
                    "goal_deg": goal_deg,
                    "goal_foot_norm": goal_foot_norm,
                    "leg_support": [1.0, 1.0, 1.0, 1.0],
                    "speed_scale": speed_scale,
                    "duration_s": duration_s,
                    "is_stand": True,
                    "from_nonstanding": bool(from_nonstanding or max_delta > 45.0),
                    "via": bool(action.get("via", False)),
                }
            )
            cursor_deg = list(goal_deg)
            posture_initialized = True
            continue

        if name in ("move", "pose"):
            physical_start_deg = list(raw_initial_deg) if not posture_initialized else list(cursor_deg)
            if isinstance(action.get("curve_spec"), dict):
                traj_seg = _compile_curve_spec_segment(
                    action["curve_spec"],
                    index=index,
                    action=action,
                    start_deg=physical_start_deg,
                    speed_scale=speed_scale,
                    manifold=manifold,
                    live_body=b_proj,
                )
                raw_segments.append(traj_seg)
                cursor_deg = list(traj_seg["end_deg"])
                posture_initialized = True
                continue

            from_nonstanding = (not posture_initialized) and _is_nonstanding_posture(raw_initial_deg)
            moving = [args["joint"]] if name == "move" else list(args["joints"])
            raw_targets = [args["angle_deg"]] if name == "move" else list(args["angles_deg"])
            ref = args.get("reference", "absolute")
            candidate = list(cursor_deg)
            for j_name, val in zip(moving, raw_targets):
                j_idx = JOINTS.index(j_name)
                if ref == "current":
                    candidate[j_idx] = cursor_deg[j_idx] + float(val)
                elif ref == "home":
                    candidate[j_idx] = home_deg[j_idx] + float(val)
                else:
                    candidate[j_idx] = float(val)
            goal_deg, goal_foot_norm = manifold.project_angles_deg(candidate, body=b_proj)
            is_stand_goal = _is_stand_goal(goal_deg, stand_ref_deg)
            explicit_sup = action.get("leg_support")
            if isinstance(explicit_sup, (list, tuple)) and len(explicit_sup) == 4:
                support = [float(v) for v in explicit_sup]
            else:
                support = [1.0, 1.0, 1.0, 1.0] if is_stand_goal else manifold.infer_leg_support(goal_deg)
            max_delta = max(abs(a - b) for a, b in zip(goal_deg, physical_start_deg))
            if is_stand_goal:
                from_nonstanding = bool(from_nonstanding or _is_nonstanding_posture(physical_start_deg) or max_delta > 45.0)
            duration_s = _pose_segment_duration_s(
                max_delta,
                speed_scale,
                is_stand=is_stand_goal,
                from_nonstanding=from_nonstanding,
                stance_shoulder_delta_deg=_stance_shoulder_delta_deg(physical_start_deg, goal_deg, support),
            )
            raw_segments.append(
                {
                    "kind": "pose_goal",
                    "index": index,
                    "action": action,
                    "start_deg": physical_start_deg,
                    "goal_deg": goal_deg,
                    "goal_foot_norm": goal_foot_norm,
                    "leg_support": support,
                    "speed_scale": speed_scale,
                    "duration_s": duration_s,
                    "is_stand": is_stand_goal,
                    "from_nonstanding": bool(from_nonstanding),
                    "via": bool(action.get("via", False)),
                }
            )
            cursor_deg = list(goal_deg)
            posture_initialized = True
            continue

        if name in ("feet", "body"):
            physical_start_deg = list(raw_initial_deg) if not posture_initialized else list(cursor_deg)
            from_nonstanding = False
            if not posture_initialized:
                if name == "body" and classify_posture_stance(raw_initial_deg) == "prone":
                    cursor_deg, _ = manifold.project_angles_deg(STAND_ANGLES_DEG, body=b_proj)
                    from_nonstanding = True
                elif _is_nonstanding_posture(raw_initial_deg):
                    from_nonstanding = True
                posture_initialized = True
            resolved = manifold.resolve_spatial_deg(action, cursor_deg)
            goal_deg, goal_foot_norm = manifold.project_angles_deg(resolved, body=b_proj)
            is_stand_goal = _is_stand_goal(goal_deg, stand_ref_deg)
            explicit_sup = action.get("leg_support")
            if isinstance(explicit_sup, (list, tuple)) and len(explicit_sup) == 4:
                support = [float(v) for v in explicit_sup]
            else:
                support = [1.0, 1.0, 1.0, 1.0] if is_stand_goal else manifold.infer_leg_support(goal_deg)
            max_delta = max(abs(a - b) for a, b in zip(goal_deg, physical_start_deg))
            if is_stand_goal:
                from_nonstanding = bool(from_nonstanding or _is_nonstanding_posture(physical_start_deg) or max_delta > 45.0)
            duration_s = _pose_segment_duration_s(
                max_delta,
                speed_scale,
                is_stand=is_stand_goal,
                from_nonstanding=from_nonstanding,
                stance_shoulder_delta_deg=_stance_shoulder_delta_deg(physical_start_deg, goal_deg, support),
            )
            raw_segments.append(
                {
                    "kind": "pose_goal",
                    "index": index,
                    "action": action,
                    "start_deg": physical_start_deg,
                    "goal_deg": goal_deg,
                    "goal_foot_norm": goal_foot_norm,
                    "leg_support": support,
                    "speed_scale": speed_scale,
                    "duration_s": duration_s,
                    "is_stand": is_stand_goal,
                    "from_nonstanding": bool(from_nonstanding),
                    "via": bool(action.get("via", False)),
                }
            )
            cursor_deg = list(goal_deg)
            continue

        if name == "oscillate":
            if "joint" in args:
                moving = [args["joint"]]
                j_indices = [JOINTS.index(args["joint"])]
                centers = [cursor_deg[j_indices[0]]]
                amps = [float(args["amplitude_deg"])]
            else:
                moving = list(args["joints"])
                j_indices = [JOINTS.index(j) for j in moving]
                ref = args.get("reference", "absolute")
                centers = []
                for j_idx, c_val in zip(j_indices, args.get("center_deg", [0.0] * len(j_indices))):
                    if ref == "current":
                        centers.append(cursor_deg[j_idx] + float(c_val))
                    elif ref == "home":
                        centers.append(home_deg[j_idx] + float(c_val))
                    else:
                        centers.append(float(c_val))
                raw_amp = args["amplitude_deg"]
                amps = [float(a) for a in raw_amp] if isinstance(raw_amp, (list, tuple)) else [float(raw_amp)] * len(j_indices)
            max_amp = max((abs(a) for a in amps), default=15.0)
            default_hz = max(0.65, min(2.6, (235.0 * speed_scale) / max(12.0, 4.0 * max_amp)))
            hz = max(0.2, min(4.0, float(args.get("hz", default_hz))))
            cycles = max(0.5, float(args["cycles"]))
            osc_duration = cycles / hz
            center_pose = list(cursor_deg)
            for j_idx, c_deg in zip(j_indices, centers):
                center_pose[j_idx] = c_deg
            end_deg, _ = manifold.project_angles_deg(center_pose, body=b_proj)
            support = manifold.infer_leg_support(end_deg)
            raw_segments.append(
                {
                    "kind": "oscillate_goal",
                    "index": index,
                    "action": action,
                    "base_deg": list(center_pose),
                    "joint_indices": j_indices,
                    "centers_deg": centers,
                    "amplitudes_deg": amps,
                    "hz": hz,
                    "cycles": cycles,
                    "leg_support": support,
                    "speed_scale": max(0.20, speed_scale),
                    "duration_s": osc_duration + 0.12,
                    "end_deg": end_deg,
                }
            )
            cursor_deg = list(end_deg)
            posture_initialized = True
            continue

        raise ValueError(f"Unsupported operation in neural pose sequencer: {name}")

    return _coalesce_via_pose_segments(raw_segments, manifold, live_body=b_proj)


def _finite_number(value: object, field_name: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise ValueError(f"{field_name} must be a finite number")
    return float(value)


def validate_motion_intent(raw: dict | None) -> dict[str, object] | None:
    """Validate and normalize a structured conversational NeuralPose intent.

    Returns `None` when no structured preset or attitude coordinate is present.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("intent must be an object")
    unknown = set(raw) - MOTION_INTENT_FIELDS
    if unknown:
        raise ValueError(f"Unknown motion intent fields: {', '.join(sorted(unknown))}")

    out: dict[str, object] = {}
    if raw.get("preset") is not None:
        if not isinstance(raw["preset"], str):
            raise ValueError("preset must be a string")
        preset = raw["preset"].strip().lower().replace("-", "_").replace(" ", "_")
        if preset:
            if preset not in PARAMETERIZED_MOTION_PRESETS:
                raise ValueError(f"Unsupported motion intent preset: {preset}")
            out["preset"] = preset

    for num_key in (
        "yaw_deg",
        "pitch_deg",
        "roll_deg",
        "dx_mm",
        "dy_mm",
        "dz_mm",
        "stance_width_deg",
        "hold_s",
        "speed_pct",
    ):
        if raw.get(num_key) is not None:
            val = _finite_number(raw[num_key], num_key)
            if num_key == "hold_s" and not (0.0 <= val <= 10.0):
                raise ValueError("hold_s must be between 0 and 10 seconds")
            if num_key == "speed_pct" and not (10.0 <= val <= 100.0):
                raise ValueError("speed_pct must be between 10 and 100")
            out[num_key] = val

    if raw.get("cycles") is not None:
        if type(raw["cycles"]) is not int or not (1 <= raw["cycles"] <= 6):
            raise ValueError("cycles must be an integer between 1 and 6")
        out["cycles"] = int(raw["cycles"])

    if raw.get("side") is not None:
        if not isinstance(raw["side"], str):
            raise ValueError("side must be left or right")
        side = raw["side"].strip().lower()
        if side:
            if side not in ("left", "right"):
                raise ValueError("side must be left or right")
            out["side"] = side

    if raw.get("face") is not None:
        if not isinstance(raw["face"], str):
            raise ValueError("face must be a string")
        expr = raw["face"].strip()
        if expr:
            if expr not in _valid_face_set():
                raise ValueError(f"Unsupported face expression: {expr}")
            out["face"] = expr

    has_primary = "preset" in out or any(
        k in out
        for k in ("yaw_deg", "pitch_deg", "roll_deg", "dx_mm", "dy_mm", "dz_mm", "stance_width_deg")
    )
    return out if has_primary else None


def describe_motion_intent(intent: dict[str, object]) -> str:
    """Deterministic human-readable summary for episodes/recordings when description is omitted."""
    preset = str(intent.get("preset") or "orient")
    parts: list[str] = []
    for key, label in (
        ("yaw_deg", "yaw"),
        ("pitch_deg", "pitch"),
        ("roll_deg", "roll"),
        ("dx_mm", "dx"),
        ("dy_mm", "dy"),
        ("dz_mm", "dz"),
        ("stance_width_deg", "wid"),
    ):
        if key in intent:
            parts.append(f"{label}={float(intent[key]):.1f}")
    if "side" in intent:
        parts.append(f"side={intent['side']}")
    if "cycles" in intent:
        parts.append(f"cycles={intent['cycles']}")
    return f"{preset} ({', '.join(parts)})" if parts else preset


def _anchor_state_fast(fb: _FastNumPyBody, base_deg: list[float] | tuple[float, ...]) -> tuple[np.ndarray, np.ndarray]:
    cache = getattr(fb, "_anchor_state_cache", None)
    if cache is None:
        cache = {}
        setattr(fb, "_anchor_state_cache", cache)
    key = tuple(round(float(v), 3) for v in base_deg)
    entry = cache.get(key)
    if entry is None:
        q_seed = np.deg2rad(np.asarray(key, dtype=np.float64).reshape(1, 4, 3))
        q_clamped = np.clip(q_seed, fb.low[None, ...], fb.high[None, ...])
        q_seed_b, _ = fb.bounded(q_clamped, max_iters=3)
        feet_np, _ = fb.forward(q_seed_b)
        entry = (q_seed_b[0], feet_np[0])
        cache[key] = entry
    return entry


def _fast_ray_backoff_rad(
    fb: _FastNumPyBody,
    desired_bad: np.ndarray,
    q_anchor_43: np.ndarray | None = None,
    *,
    max_jump_rad: float = math.radians(115.0),
) -> np.ndarray:
    """Single-call vectorized ray backoff `(B, 4, 3) -> (B, 12)` toward `q_anchor_43` without branch flips."""
    b_cnt = desired_bad.shape[0]
    anc_q = fb.q0 if q_anchor_43 is None else q_anchor_43
    anc_feet, _ = fb.forward(anc_q[None, ...])
    anc_f = anc_feet[0]
    scales = np.array([0.92, 0.84, 0.75, 0.65, 0.54, 0.42, 0.28, 0.14, 0.0], dtype=np.float64)
    delta = desired_bad - anc_f[None, ...]
    targets = anc_f[None, None, :, :] + delta[:, None, :, :] * scales[None, :, None, None]
    q_k, ok_k = fb.inverse(targets)
    branch_k = np.amax(np.abs(q_k - anc_q[None, None, :, :]), axis=-1) <= max_jump_rad
    inb_k = np.all((q_k >= fb.low[None, None, :, :]) & (q_k <= fb.high[None, None, :, :]), axis=-1)
    q_k = np.clip(q_k, fb.low[None, None, :, :], fb.high[None, None, :, :])
    _, closed_k = fb.forward(q_k)
    valid_k = ok_k & branch_k & (inb_k | closed_k) & fb._pulse_valid(q_k)
    q_k[:, -1, :, :] = anc_q[None, :, :]
    valid_k[:, -1, :] = True
    best_idx = np.argmax(valid_k, axis=1)  # (B, 4) first valid scale closest to 1.0
    selected = np.take_along_axis(q_k, best_idx[:, None, :, None], axis=1)[:, 0, :, :]
    return selected.reshape(b_cnt, 12)


_ELEVATED_FRONT_DX_SHIFTS_MM = np.array([0.0, 18.0, 34.0, 48.0, -14.0], dtype=np.float64)
_ELEVATED_FRONT_H_RAD = np.linspace(-30.0, 20.0, 5, dtype=np.float64) * (math.pi / 180.0)
_ELEV_DX_GRID, _ELEV_H_GRID = np.meshgrid(_ELEVATED_FRONT_DX_SHIFTS_MM, _ELEVATED_FRONT_H_RAD, indexing="ij")
_ELEV_DX_FLAT = _ELEV_DX_GRID.ravel()
_ELEV_H_FLAT = _ELEV_H_GRID.ravel()
_ELEV_H_COS = np.cos(_ELEV_H_FLAT)[None, :, None]
_ELEV_H_SIN = np.sin(_ELEV_H_FLAT)[None, :, None]


def _solve_elevated_front_legs_fast(
    fb: _FastNumPyBody,
    front_targets_b43: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Closed-form 2-front-leg high-Z solver `(B, 4, 3) -> (q_front (B, 2, 3), ok_front (B, 2))` in < 0.10 ms.

    Solves both below-shoulder (`z_local <= 0`) and above-shoulder (`z_local > 0`) 4-bar configurations
    at exact target Z across clamped shoulder angles `[-30, +20]` deg and forward arc shifts.
    """
    bsz = front_targets_b43.shape[0]
    k_cnt = _ELEV_DX_FLAT.size
    base_f = front_targets_b43[:, None, 2:4, :]

    sh_f = fb.shoulder[2:4]
    sg_f = fb.sign[2:4]
    tr_f = fb.translation[2:4]
    rf_f = fb.reference[2:4]
    mr_f = fb.mirror[2:4]
    l2_f = fb.length2[2:4]
    ln_f = fb.length[2:4]
    dx0_f = fb.dx0[2:4]
    dz0_f = fb.dz0[2:4]
    q0_cr_f = fb.q0[2:4, 2]
    cbr_f = fb.crank_branch[2:4]
    low_f = fb.low[2:4]
    high_f = fb.high[2:4]
    ph_f = fb.pulse_home[2:4]
    hm_f = fb.home[2:4]
    ps_f = fb.pulse_scale[2:4]

    vx = (base_f[..., 0] + _ELEV_DX_FLAT[None, :, None] - sh_f[:, 0]) * sg_f[:, 0]
    vy = (base_f[..., 1] - sh_f[:, 1]) * sg_f[:, 1]
    vz = (base_f[..., 2] - sh_f[:, 2]) * sg_f[:, 2]
    y_off = tr_f[:, 1] + rf_f[:, 1]
    z_loc = (vz - _ELEV_H_SIN * y_off) / _ELEV_H_COS
    vy_ach = _ELEV_H_COS * y_off - _ELEV_H_SIN * z_loc
    y_err = np.abs(vy_ach - vy)

    x = (vx - tr_f[:, 0]) * mr_f - fb.O[0]
    z_p = z_loc - tr_f[:, 2] - fb.O[1]
    along, height, valid = fb._circle(x * x + z_p * z_p, fb.A, ln_f)
    ax = fb.O[0] + along * x - height * z_p
    az = fb.O[1] + along * z_p + height * x
    bx = fb.O[0] + along * x + height * z_p
    bz = fb.O[1] + along * z_p - height * x
    first = (ax - dx0_f) ** 2 + (az - dz0_f) ** 2 <= (bx - dx0_f) ** 2 + (bz - dz0_f) ** 2
    dx = np.where(first, ax, bx)
    dz = np.where(first, az, bz)
    lx = x + fb.O[0] - dx
    lz = z_p + fb.O[1] - dz
    lc = (lx * rf_f[:, 0] + lz * rf_f[:, 2]) / l2_f
    ls = (lz * rf_f[:, 0] - lx * rf_f[:, 2]) / l2_f
    bc = fb.cb0 * lc - fb.sb0 * ls
    bs = fb.sb0 * lc + fb.cb0 * ls
    ex = dx + fb.b * bc
    ez = dz + fb.b * bs
    cx = ex - fb.C[0]
    cz = ez - fb.C[1]
    ca, cht, crank_ok = fb._circle(cx * cx + cz * cz, fb.r, fb.L)
    px0 = fb.C[0] + ca * cx + cht * cz
    pz0 = fb.C[1] + ca * cz - cht * cx
    ang0 = fb._wrap(np.arctan2(pz0 - fb.C[1], px0 - fb.C[0]) - fb.t0)
    ok0 = ((cx * (pz0 - fb.C[1]) - cz * (px0 - fb.C[0])) * cbr_f > 0.0) & (
        ((px0 - dx) * (ez - dz) - (pz0 - dz) * (ex - dx)) * fb.branch >= 0.0
    )
    px1 = fb.C[0] + ca * cx - cht * cz
    pz1 = fb.C[1] + ca * cz + cht * cx
    ang1 = fb._wrap(np.arctan2(pz1 - fb.C[1], px1 - fb.C[0]) - fb.t0)
    ok1 = ((cx * (pz1 - fb.C[1]) - cz * (px1 - fb.C[0])) * cbr_f > 0.0) & (
        ((px1 - dx) * (ez - dz) - (pz1 - dz) * (ex - dx)) * fb.branch >= 0.0
    )
    d0 = np.abs(fb._wrap(ang0 - q0_cr_f))
    d1 = np.abs(fb._wrap(ang1 - q0_cr_f))
    choose = ok0 & (~ok1 | (d0 <= d1))
    theta = np.where(choose, ang0, ang1)
    h_all = np.broadcast_to(_ELEV_H_FLAT[None, :, None], (bsz, k_cnt, 2))
    q = np.stack((h_all, fb._wrap(np.arctan2(dz - fb.O[1], dx - fb.O[0]) - fb.a0), theta), axis=-1)
    pulse = np.floor(ph_f + (np.rad2deg(q) - hm_f) * ps_f + 0.5)
    pulse_ok = np.all((pulse[..., 1:] >= 300.0) & (pulse[..., 1:] <= 2950.0), axis=-1) & np.all(
        (pulse >= 1.0) & (pulse <= 65535.0), axis=-1
    )
    inb = valid & crank_ok & (ok0 | ok1) & np.all((q >= low_f) & (q <= high_f), axis=-1) & pulse_ok
    cost = np.where(
        inb,
        y_err + 0.04 * np.abs(_ELEV_DX_FLAT)[None, :, None],
        1e9,
    )
    best_k = np.argmin(cost, axis=1)
    b_idx = np.arange(bsz)[:, None]
    l_idx = np.arange(2)[None, :]
    return q[b_idx, best_k, l_idx], np.any(inb, axis=1)


def _decode_local_feet_batch_fast(
    fb: _FastNumPyBody,
    desired_feet_batch: np.ndarray,
    q_anchor_43: np.ndarray,
    *,
    elevated_front_arc: bool = False,
) -> np.ndarray:
    """Decode `(N, 4, 3)` foot targets near `q_anchor_43` in < 0.2 ms.

    When `elevated_front_arc=True`, high-Z front-paw targets (`z > 35 mm`) are solved
    across both below-shoulder and above-shoulder 4-bar branches at exact requested Z
    before any radial backoff.
    """
    bsz = desired_feet_batch.shape[0]
    raw_norm = (desired_feet_batch - fb.origin[None, ...]) / fb.scale[None, ...]
    if elevated_front_arc:
        norm_batch = raw_norm.copy()
        clamped_feet = desired_feet_batch.copy()
    else:
        norm_batch = np.clip(raw_norm, -1.0, 1.0)
        clamped_feet = fb.origin[None, ...] + norm_batch * fb.scale[None, ...]
    q_inv, geom_ok = fb.inverse(clamped_feet)
    max_jump = math.radians(175.0 if elevated_front_arc else 74.0)
    branch_ok = geom_ok & (np.amax(np.abs(q_inv - q_anchor_43[None, ...]), axis=-1) <= max_jump)
    q_cand = np.clip(q_inv, fb.low[None, ...], fb.high[None, ...])
    planar_inb = (
        branch_ok
        & (q_inv[..., 1] >= fb.low[None, :, 1])
        & (q_inv[..., 1] <= fb.high[None, :, 1])
        & (q_inv[..., 2] >= fb.low[None, :, 2])
        & (q_inv[..., 2] <= fb.high[None, :, 2])
    )
    need_planar = branch_ok & (~planar_inb)
    if np.any(need_planar):
        _, closed_cl = fb.forward(q_cand)
        leg_ok = np.where(need_planar, closed_cl, planar_inb)
    else:
        leg_ok = planar_inb
    pulse_leg_ok = fb._pulse_valid(q_cand)
    leg_full_ok = leg_ok & pulse_leg_ok
    if elevated_front_arc:
        high_or_bad_f = (~leg_full_ok[:, 2:4]) | (clamped_feet[:, 2:4, 2] > 52.0)
        if np.any(high_or_bad_f):
            bad_f_rows = np.where(np.any(high_or_bad_f, axis=1))[0]
            q_hi_f, ok_hi_f = _solve_elevated_front_legs_fast(fb, clamped_feet[bad_f_rows])
            pts_hi_f = None
            for f_off, li in enumerate((2, 3)):
                hit_mask = high_or_bad_f[bad_f_rows, f_off] & ok_hi_f[:, f_off]
                if np.any(hit_mask):
                    orig_rows = bad_f_rows[hit_mask]
                    q_cand[orig_rows, li] = q_hi_f[hit_mask, f_off]
                    leg_full_ok[orig_rows, li] = True
                    if pts_hi_f is None:
                        q_tmp = q_cand[bad_f_rows].copy()
                        q_tmp[:, 2:4] = q_hi_f
                        pts_hi_f, _ = fb.forward(q_tmp)
                    norm_batch[orig_rows, li] = (pts_hi_f[hit_mask, li] - fb.origin[li]) / fb.scale
    row_ok = np.all(leg_full_ok, axis=-1)
    if np.all(row_ok):
        return q_cand.reshape(bsz, 12)

    out = q_cand.reshape(bsz, 12)
    bad_rows = np.where(~row_ok)[0]
    bo_rad = _fast_ray_backoff_rad(fb, clamped_feet[bad_rows], q_anchor_43, max_jump_rad=max_jump).reshape(
        len(bad_rows), 4, 3
    )
    for b_local, r_idx in enumerate(bad_rows):
        for li in range(4):
            if not bool(leg_full_ok[r_idx, li]):
                q_cand[r_idx, li] = bo_rad[b_local, li]
    out = q_cand.reshape(bsz, 12)
    still_bad = np.where(~np.all(fb._pulse_valid(q_cand), axis=-1))[0]
    if len(still_bad) > 0:
        out[still_bad] = _fast_ray_backoff_rad(fb, clamped_feet[still_bad], q_anchor_43, max_jump_rad=max_jump)
    return out


_COUPLED_DTX_CANDIDATES_MM = np.array(
    [0.0, -3.0, -6.0, -9.0, -12.0, -16.0, -20.0, -24.0, 3.0, 6.0],
    dtype=np.float64,
)
_LEG_Y_SIGNS = np.array([1.0, -1.0, 1.0, -1.0], dtype=np.float64)


def _resolve_spatial_deg_batch_fast(
    manifold: PoseManifold,
    base_deg: list[float] | tuple[float, ...],
    transforms: list[tuple[tuple[float, float, float], tuple[float, float, float]]],
    *,
    stance_width_deg: float | list[float] = 0.0,
    couple_dx: bool = True,
    live_body=None,
) -> list[list[float]]:
    """< 0.5 ms vectorized pure-NumPy 4-bar manifold solver for 1..N attitude transforms around `base_deg`.

    When `couple_dx=True`, preserves `dtx=0` whenever all 4 legs already clear the calibrated `-27.87 deg`
    carrier floor, and automatically couples the smallest rearward/fore-aft hip shift `dtx` needed when
    deep crouch (`dz < -12 mm`) or steep pitch/roll would otherwise saturate the carrier floor.
    """
    fb = _fast_numpy_body(manifold.body if live_body is None else live_body)
    q_anchor_43, feet_43 = _anchor_state_fast(fb, base_deg)
    pivot = getattr(manifold, "_pivot_np", None)
    if pivot is None:
        pivot = np.asarray(
            manifold.geometry.get("continuous_walk", {}).get("body_rotation_pivot_mm", [0.0, 0.0, 65.0]),
            dtype=np.float64,
        )
        setattr(manifold, "_pivot_np", pivot)

    n = len(transforms)
    if n == 0:
        return []
    if isinstance(stance_width_deg, (list, tuple, np.ndarray)):
        wid_arr = np.asarray(stance_width_deg, dtype=np.float64)
    else:
        wid_arr = np.full(n, float(stance_width_deg), dtype=np.float64)

    is_sit_anchor = (float(base_deg[2]) > -25.0) and (float(base_deg[8]) < -45.0)
    is_low_anchor = (float(base_deg[1]) < -14.0) or (float(base_deg[7]) < -14.0)
    dz_thresh = -2.5 if is_low_anchor else -10.5
    pitch_thresh = 7.0 if is_low_anchor else 10.5

    tr_arr = np.asarray([t[0] for t in transforms], dtype=np.float64)
    rot_deg_arr = np.asarray([t[1] for t in transforms], dtype=np.float64)
    tx_a = tr_arr[:, 0].copy()
    ty_a = tr_arr[:, 1]
    tz_a = tr_arr[:, 2]
    rx_d = rot_deg_arr[:, 0]
    ry_d = rot_deg_arr[:, 1]
    rz_d = rot_deg_arr[:, 2]

    if couple_dx:
        dtx = np.zeros(n, dtype=np.float64)
        dtx += np.where(tz_a < dz_thresh, (tz_a - dz_thresh) * 0.78, 0.0)
        dtx -= np.where(np.abs(ry_d) > pitch_thresh, (np.abs(ry_d) - pitch_thresh) * 0.55, 0.0)
        dtx -= np.where(np.abs(rx_d) > 10.5, (np.abs(rx_d) - 10.5) * 0.45, 0.0)
        if is_sit_anchor:
            dtx = np.where(ry_d > 0.0, 0.0, dtx)
        tx_a = np.where(dtx != 0.0, np.maximum(-34.0, tx_a + np.maximum(-22.0, dtx)), tx_a)

    rx = np.deg2rad(rx_d)
    ry = np.deg2rad(ry_d)
    rz = np.deg2rad(rz_d)
    cx, sx = np.cos(rx), np.sin(rx)
    cy, sy = np.cos(ry), np.sin(ry)
    cz, sz = np.cos(rz), np.sin(rz)

    wf = np.broadcast_to(feet_43[None, :, :], (n, 4, 3)).copy()
    if np.any(np.abs(wid_arr) > 1e-6):
        wf[:, :, 1] += (70.0 * np.sin(np.deg2rad(wid_arr)))[:, None] * _LEG_Y_SIGNS[None, :]

    tr_full = np.stack((tx_a, ty_a, tz_a), axis=-1)[:, None, :]
    diff = wf - tr_full - pivot[None, None, :]
    dx_d, dy_d, dz_d = diff[..., 0], diff[..., 1], diff[..., 2]
    r00 = cz * cy
    r01 = cz * sy * sx - sz * cx
    r02 = cz * sy * cx + sz * sx
    r10 = sz * cy
    r11 = sz * sy * sx + cz * cx
    r12 = sz * sy * cx - cz * sx
    r20 = -sy
    r21 = cy * sx
    r22 = cy * cx
    desired_batch = np.stack(
        (
            pivot[0] + dx_d * r00[:, None] + dy_d * r10[:, None] + dz_d * r20[:, None],
            pivot[1] + dx_d * r01[:, None] + dy_d * r11[:, None] + dz_d * r21[:, None],
            pivot[2] + dx_d * r02[:, None] + dy_d * r12[:, None] + dz_d * r22[:, None],
        ),
        axis=-1,
    )

    q_solved = _decode_local_feet_batch_fast(fb, desired_batch, q_anchor_43)
    return np.rad2deg(q_solved).tolist()


def _resolve_spatial_deg_fast(
    manifold: PoseManifold,
    base_deg: list[float] | tuple[float, ...],
    *,
    translation_mm: tuple[float, float, float] = (0.0, 0.0, 0.0),
    rotation_deg: tuple[float, float, float] = (0.0, 0.0, 0.0),
    stance_width_deg: float = 0.0,
    couple_dx: bool = True,
    live_body=None,
) -> list[float]:
    return _resolve_spatial_deg_batch_fast(
        manifold,
        base_deg,
        [(translation_mm, rotation_deg)],
        stance_width_deg=stance_width_deg,
        couple_dx=couple_dx,
        live_body=live_body,
    )[0]


def _project_angles_fast(
    manifold: PoseManifold,
    angles_deg: list[float] | tuple[float, ...],
    *,
    live_body=None,
) -> list[float]:
    fb = _fast_numpy_body(manifold.body if live_body is None else live_body)
    q_anchor_43, _ = _anchor_state_fast(fb, angles_deg)
    return np.rad2deg(q_anchor_43.reshape(12)).tolist()


def _project_frames_batch_fast(
    fb: _FastNumPyBody,
    frames_deg_raw: np.ndarray,
    q_anchor_43: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Batch-project `(T, 12)` deg frames onto closed 4-bar + electrical bounds in < 0.4 ms."""
    q_in = np.deg2rad(np.asarray(frames_deg_raw, dtype=np.float64)).reshape(-1, 4, 3)
    t_len = q_in.shape[0]
    q_clamped = np.clip(q_in, fb.low[None, ...], fb.high[None, ...])
    q_b, valid = fb.bounded(q_clamped, max_iters=3)
    pts, fvalid = fb.forward(q_b)
    ok_full = valid & fvalid & fb._pulse_valid(q_b)
    if np.all(ok_full):
        foot_norm = np.clip((pts - fb.origin[None, ...]) / fb.scale[None, ...], -1.0, 1.0).reshape(t_len, 12)
        return np.rad2deg(q_b.reshape(t_len, 12)), foot_norm
    ok = valid & fvalid
    if not np.all(ok):
        q_fb = np.broadcast_to(fb.q0[None, ...], q_b.shape)
        q_b = np.where(ok[..., None], q_b, q_fb)
        pts, _ = fb.forward(q_b)
    anchor = fb.q0 if q_anchor_43 is None else q_anchor_43
    q_dec = _decode_local_feet_batch_fast(fb, pts, anchor).reshape(t_len, 4, 3)
    q_dec = np.where(ok_full[..., None], q_b, q_dec)
    pts_c, _ = fb.forward(q_dec)
    foot_norm = np.clip((pts_c - fb.origin[None, ...]) / fb.scale[None, ...], -1.0, 1.0).reshape(t_len, 12)
    return np.rad2deg(q_dec.reshape(t_len, 12)), foot_norm


def _pose_op(
    angles_deg: list[float],
    speed_pct: float,
    *,
    joints: list[str] | None = None,
    taper_deg: float = 2.0,
    via: bool = False,
    leg_support: list[float] | None = None,
    curve_spec: dict | None = None,
) -> dict:
    op: dict[str, object] = {
        "name": "pose",
        "arguments": {
            "joints": list(JOINTS) if joints is None else list(joints),
            "angles_deg": [round(float(v), 3) for v in angles_deg],
            "reference": "absolute",
            "speed_pct": round(float(speed_pct), 1),
            "taper_deg": round(0.0 if via else float(taper_deg), 1),
        },
    }
    if via:
        op["via"] = True
    if leg_support is not None:
        op["leg_support"] = [round(float(v), 2) for v in leg_support]
    if curve_spec is not None:
        op["curve_spec"] = curve_spec
    return op


def _face_op(expr: str) -> dict:
    return {"name": "face", "arguments": {"expr": expr}}


def _hold_op(seconds: float) -> dict:
    return {"name": "hold", "arguments": {"seconds": round(max(0.02, float(seconds)), 2)}}


def compile_parameterized_intent(
    intent: dict[str, object],
    observation: dict,
    manifold: PoseManifold,
    *,
    live_body=None,
    sustain_face: bool = False,
    suppress_default_face: bool = False,
) -> dict[str, object]:
    """Compile a structured conversational NeuralPose intent in < 2 ms without LLM calls.

    Sign conventions (matching Environment Mode perception & V2 body axes):
    - `yaw_deg`:          `+left / -right` (matches `perception.objects[].bearing_deg`)
    - `pitch_deg`:        `+up / -down` (mapped to `ry = -pitch_deg` around V2 `+Y` left axis)
    - `roll_deg`:         `+right / -left` curious head/torso roll (`rx = +roll_deg`)
    - `dx_mm`:            `+forward / -rearward` torso shift in mm
    - `dy_mm`:            `+left / -right` torso lateral CoM shift in mm
    - `dz_mm`:            `+up / -down` vertical torso shift in mm (with automatic `dx` carrier-floor avoidance)
    - `stance_width_deg`: `+outward / -inward` symmetric shoulder stance splay in degrees
    """
    normalized = validate_motion_intent(intent)
    if normalized is None:
        raise ValueError(
            "Motion intent requires a preset or attitude offset (yaw_deg, pitch_deg, roll_deg, dx_mm, dy_mm, dz_mm, stance_width_deg)"
        )

    live_deg = usable_joint_angles_deg(observation)
    current_stance = classify_posture_stance(live_deg)
    preset = str(normalized.get("preset") or "orient")
    speed_pct = float(normalized.get("speed_pct", 70.0))
    hold_s = float(normalized["hold_s"]) if "hold_s" in normalized else None
    explicit_face = str(normalized["face"]) if "face" in normalized else None

    def _leading_face(default_expr: str) -> list[dict]:
        if explicit_face is not None:
            return [_face_op(explicit_face)]
        if suppress_default_face:
            return []
        return [_face_op(default_expr)]

    def _trailing_face(reset_expr: str) -> list[dict]:
        if sustain_face and explicit_face is None:
            return []
        return [_face_op(explicit_face or reset_expr)]

    has_attitude = any(
        k in normalized
        for k in ("yaw_deg", "pitch_deg", "roll_deg", "dx_mm", "dy_mm", "dz_mm", "stance_width_deg")
    )
    raw_yaw = float(normalized.get("yaw_deg", 0.0))
    raw_pitch = float(normalized.get("pitch_deg", 0.0))
    raw_roll = float(normalized.get("roll_deg", 0.0))
    raw_dx = float(normalized.get("dx_mm", 0.0))
    raw_dy = float(normalized.get("dy_mm", 0.0))
    raw_dz = float(normalized.get("dz_mm", 0.0))
    raw_wid = float(normalized.get("stance_width_deg", 0.0))

    stance_anchors: dict[str, tuple[float, ...]] = {
        "stand": STAND_ANGLES_DEG,
        "sit": SIT_ANGLES_DEG,
        "crouch": CROUCH_ANGLES_DEG,
        "rest": REST_ANGLES_DEG,
        "lay_down": LAY_DOWN_ANGLES_DEG,
    }

    def clamp_for_stance(
        stance_name: str,
        y: float,
        p: float,
        r: float,
        dz: float,
        dx: float = 0.0,
        dy: float = 0.0,
        wid: float = 0.0,
    ) -> tuple[float, float, float, float, float, float, float]:
        if stance_name == "sit":
            return (
                max(-18.0, min(18.0, y)),
                max(-20.0, min(14.0, p)),
                max(-12.0, min(12.0, r)),
                max(-14.0, min(12.0, dz)),
                max(-26.0, min(24.0, dx)),
                max(-20.0, min(20.0, dy)),
                max(-10.0, min(16.0, wid)),
            )
        if stance_name == "crouch":
            return (
                max(-22.0, min(22.0, y)),
                max(-16.0, min(16.0, p)),
                max(-14.0, min(14.0, r)),
                max(-18.0, min(16.0, dz)),
                max(-28.0, min(28.0, dx)),
                max(-24.0, min(24.0, dy)),
                max(-12.0, min(18.0, wid)),
            )
        return (
            max(-22.0, min(22.0, y)),
            max(-20.0, min(20.0, p)),
            max(-16.0, min(16.0, r)),
            max(-34.0, min(14.0, dz)),
            max(-30.0, min(30.0, dx)),
            max(-26.0, min(26.0, dy)),
            max(-12.0, min(18.0, wid)),
        )

    # 1. Explicit stance transitions (`stand`, `sit`, `crouch`, `lay_down`, `rest`)
    if preset in ("stand", "sit", "crouch", "lay_down", "rest"):
        target_stance = "prone" if preset in ("lay_down", "rest") else preset
        face_expr = explicit_face or preset
        if preset == "stand" and not has_attitude:
            prog: list[dict] = [*_leading_face(face_expr), {"name": "stand", "arguments": {}}]
            if hold_s and hold_s > 0.0:
                prog.append(_hold_op(hold_s))
            return {
                "program": prog,
                "stance": current_stance,
                "target_stance": "stand",
                "intent": normalized,
            }
        base_anchor = stance_anchors[preset]
        if preset in ("stand", "sit", "crouch") and has_attitude:
            cy, cp, cr, cdz, cdx, cdy, cwid = clamp_for_stance(
                preset, raw_yaw, raw_pitch, raw_roll, raw_dz, raw_dx, raw_dy, raw_wid
            )
            goal_deg = _resolve_spatial_deg_fast(
                manifold,
                base_anchor,
                translation_mm=(cdx, cdy, cdz),
                rotation_deg=(cr, -cp, cy),
                stance_width_deg=cwid,
                live_body=live_body,
            )
        else:
            goal_deg = _project_angles_fast(manifold, base_anchor, live_body=live_body)

        prog = list(_leading_face(face_expr))
        if preset == "lay_down" and current_stance in ("stand", "sit"):
            crouch_deg = _project_angles_fast(manifold, CROUCH_ANGLES_DEG, live_body=live_body)
            prog.append(_pose_op(crouch_deg, min(70.0, speed_pct)))
        prog.append(_pose_op(goal_deg, speed_pct))
        if hold_s and hold_s > 0.0:
            prog.append(_hold_op(hold_s))
        return {
            "program": prog,
            "stance": current_stance,
            "target_stance": target_stance,
            "intent": normalized,
        }

    # 2. Stance-preserving conversational attitudes & gestures (never force an unrequested stand-up from sit!)
    if current_stance == "sit":
        active_stance = "sit"
        base_anchor = SIT_ANGLES_DEG
    elif current_stance == "crouch":
        active_stance = "crouch"
        base_anchor = CROUCH_ANGLES_DEG
    elif current_stance == "prone":
        if preset in ("wave", "bow", "stretch"):
            active_stance = "stand"
            base_anchor = STAND_ANGLES_DEG
        else:
            active_stance = "crouch"
            base_anchor = CROUCH_ANGLES_DEG
    else:
        active_stance = "stand"
        base_anchor = STAND_ANGLES_DEG

    side = str(normalized.get("side") or ("left" if raw_yaw > 4.0 else "right"))

    if preset == "head_tilt":
        default_roll = 6.5 if side == "right" else -6.5
        eff_roll = raw_roll if "roll_deg" in normalized else default_roll
        eff_pitch = raw_pitch if "pitch_deg" in normalized else 3.0
        eff_dz = raw_dz if "dz_mm" in normalized else 2.5
        cy, cp, cr, cdz, cdx, cdy, cwid = clamp_for_stance(
            active_stance, raw_yaw, eff_pitch, eff_roll, eff_dz, raw_dx, raw_dy, raw_wid
        )
        target_deg = _resolve_spatial_deg_fast(
            manifold,
            base_anchor,
            translation_mm=(cdx, cdy, cdz),
            rotation_deg=(cr, -cp, cy),
            stance_width_deg=cwid,
            live_body=live_body,
        )
        prog = [*_leading_face("curious"), _pose_op(target_deg, speed_pct)]
        if hold_s and hold_s > 0.0:
            prog.append(_hold_op(hold_s))
        return {"program": prog, "stance": current_stance, "target_stance": active_stance, "intent": normalized}

    if preset == "perk_up":
        eff_pitch = raw_pitch if "pitch_deg" in normalized else 5.0
        eff_dz = raw_dz if "dz_mm" in normalized else (6.0 if active_stance == "sit" else 9.0)
        cy, cp, cr, cdz, cdx, cdy, cwid = clamp_for_stance(
            active_stance, raw_yaw, eff_pitch, raw_roll, eff_dz, raw_dx, raw_dy, raw_wid
        )
        target_deg = _resolve_spatial_deg_fast(
            manifold,
            base_anchor,
            translation_mm=(cdx, cdy, cdz),
            rotation_deg=(cr, -cp, cy),
            stance_width_deg=cwid,
            live_body=live_body,
        )
        prog = [*_leading_face("happy"), _pose_op(target_deg, speed_pct)]
        if hold_s and hold_s > 0.0:
            prog.append(_hold_op(hold_s))
        return {"program": prog, "stance": current_stance, "target_stance": active_stance, "intent": normalized}

    cy, cp, cr, cdz, cdx, cdy, cwid = clamp_for_stance(
        active_stance, raw_yaw, raw_pitch, raw_roll, raw_dz, raw_dx, raw_dy, raw_wid
    )

    if preset == "orient":
        settled_target_deg = _resolve_spatial_deg_fast(
            manifold,
            base_anchor,
            translation_mm=(cdx, cdy, cdz),
            rotation_deg=(cr, -cp, cy),
            stance_width_deg=cwid,
            live_body=live_body,
        )
        default_face = (
            explicit_face
            or ("curious" if abs(cr) >= 3.5 or cp >= 4.0 else ("sit" if active_stance == "sit" else "stand"))
        )
        prog = [*_leading_face(default_face), _pose_op(settled_target_deg, speed_pct)]
        if hold_s and hold_s > 0.0:
            prog.append(_hold_op(hold_s))
        return {"program": prog, "stance": current_stance, "target_stance": active_stance, "intent": normalized}

    if preset == "nod":
        cycles = int(normalized.get("cycles", 1))
        nod_amp = 6.5 if active_stance == "sit" else 7.0
        _, down_p, _, down_dz, *_ = clamp_for_stance(active_stance, cy, cp - nod_amp, cr, cdz - 2.5)
        _, up_p, _, up_dz, *_ = clamp_for_stance(active_stance, cy, cp + nod_amp * 0.75, cr, cdz + 2.0)
        settled_target_deg, down_deg, up_deg = _resolve_spatial_deg_batch_fast(
            manifold,
            base_anchor,
            [
                ((cdx, cdy, cdz), (cr, -cp, cy)),
                ((cdx, cdy, down_dz), (cr, -down_p, cy)),
                ((cdx, cdy, up_dz), (cr, -up_p, cy)),
            ],
            stance_width_deg=cwid,
            live_body=live_body,
        )
        nod_spd = min(100.0, max(60.0, speed_pct))
        prog = list(_leading_face("nod"))
        for c_idx in range(cycles):
            prog.append(_pose_op(down_deg, nod_spd, taper_deg=1.0))
            if c_idx < cycles - 1:
                prog.append(_pose_op(up_deg, nod_spd, taper_deg=1.0))
        prog.append(_pose_op(settled_target_deg, nod_spd, taper_deg=2.0))
        if hold_s and hold_s > 0.0:
            prog.append(_hold_op(hold_s))
        return {"program": prog, "stance": current_stance, "target_stance": active_stance, "intent": normalized}

    if preset == "shrug":
        _, up_p, _, up_dz, *_ = clamp_for_stance(active_stance, cy, cp + 3.0, cr, cdz + 7.5)
        settled_target_deg, shrug_deg = _resolve_spatial_deg_batch_fast(
            manifold,
            base_anchor,
            [
                ((cdx, cdy, cdz), (cr, -cp, cy)),
                ((cdx, cdy, up_dz), (cr, -up_p, cy)),
            ],
            stance_width_deg=cwid,
            live_body=live_body,
        )
        for leg_i, sh_idx in ((2, 6), (3, 9)):
            lo_deg = PoseManifold.SHOULDER_MECHANICAL_LIMITS_DEG[leg_i][0]
            shrug_deg[sh_idx] = round(max(lo_deg, shrug_deg[sh_idx] - 10.0), 3)
        prog = [
            *_leading_face("shrug"),
            _pose_op(shrug_deg, min(100.0, max(65.0, speed_pct))),
            _hold_op(hold_s if hold_s is not None else 0.35),
            _pose_op(settled_target_deg, speed_pct),
        ]
        return {"program": prog, "stance": current_stance, "target_stance": active_stance, "intent": normalized}

    if preset == "wave":
        cycles = int(normalized.get("cycles", 2))
        leg = f"front_{side}"
        leg_joint_names = [f"{leg}_shoulder", f"{leg}_carrier", f"{leg}_crank"]
        wave_spd = min(100.0, max(65.0, speed_pct))
        if active_stance == "sit":
            settled_target_deg = _resolve_spatial_deg_fast(
                manifold,
                base_anchor,
                translation_mm=(cdx, cdy, cdz),
                rotation_deg=(cr, -cp, cy),
                stance_width_deg=cwid,
                live_body=live_body,
            )
            prog = [
                *_leading_face("wave"),
                _pose_op([-25.0, 46.0, 14.0], wave_spd, joints=leg_joint_names, taper_deg=1.0),
                {
                    "name": "oscillate",
                    "arguments": {
                        "joint": f"{leg}_shoulder",
                        "amplitude_deg": 20.0,
                        "cycles": cycles,
                        "speed_pct": wave_spd,
                        "taper_deg": 0.0,
                    },
                },
                _pose_op(settled_target_deg, speed_pct),
                *_trailing_face("sit"),
            ]
        else:
            sign = 1.0 if side == "left" else -1.0
            dx_w, dy_w = -8.0, (-8.0 if side == "left" else 8.0)
            settled_target_deg, shift_deg = _resolve_spatial_deg_batch_fast(
                manifold,
                base_anchor,
                [
                    ((cdx, cdy, cdz), (cr, -cp, cy)),
                    ((dx_w, dy_w, 0.0), (0.0, 0.0, cy * 0.5)),
                ],
                stance_width_deg=cwid,
                live_body=live_body,
            )
            prog = [
                *_leading_face("wave"),
                _pose_op(shift_deg, wave_spd),
                {
                    "name": "feet",
                    "arguments": {
                        "legs": [leg],
                        "offsets_mm": [[20.0, round(sign * 18.0, 1), 50.0]],
                        "speed_pct": wave_spd,
                        "taper_deg": 0.0,
                    },
                },
                {
                    "name": "oscillate",
                    "arguments": {
                        "joint": f"{leg}_shoulder",
                        "amplitude_deg": 20.0,
                        "cycles": cycles,
                        "speed_pct": wave_spd,
                        "taper_deg": 0.0,
                    },
                },
                _pose_op(settled_target_deg, speed_pct),
                *_trailing_face(active_stance),
            ]
        return {"program": prog, "stance": current_stance, "target_stance": active_stance, "intent": normalized}

    if preset == "bow":
        if active_stance == "sit":
            _, bow_p, _, bow_dz, *_ = clamp_for_stance("sit", cy, cp - 9.5, cr, cdz - 5.0)
            settled_target_deg, bow_deg = _resolve_spatial_deg_batch_fast(
                manifold,
                SIT_ANGLES_DEG,
                [
                    ((cdx, cdy, cdz), (cr, -cp, cy)),
                    ((cdx, cdy, bow_dz), (cr, -bow_p, cy)),
                ],
                stance_width_deg=cwid,
                live_body=live_body,
            )
            prog = [
                *_leading_face("bow"),
                _pose_op(bow_deg, speed_pct),
                _hold_op(hold_s if hold_s is not None else 0.7),
                _pose_op(settled_target_deg, speed_pct),
                *_trailing_face("sit"),
            ]
        else:
            settled_target_deg = _resolve_spatial_deg_fast(
                manifold,
                base_anchor,
                translation_mm=(cdx, cdy, cdz),
                rotation_deg=(cr, -cp, cy),
                stance_width_deg=cwid,
                live_body=live_body,
            )
            bow_raw = [0.0, 12.0, -68.0, 0.0, 12.0, -68.0, 0.0, -21.0, -28.0, 0.0, -21.0, -28.0]
            bow_deg = _resolve_spatial_deg_fast(
                manifold,
                bow_raw,
                translation_mm=(0.0, 0.0, 0.0),
                rotation_deg=(0.0, 0.0, cy),
                stance_width_deg=cwid,
                live_body=live_body,
            )
            prog = [
                *_leading_face("bow"),
                _pose_op(bow_deg, speed_pct),
                _hold_op(hold_s if hold_s is not None else 0.85),
                _pose_op(settled_target_deg, speed_pct),
                *_trailing_face(active_stance),
            ]
        return {"program": prog, "stance": current_stance, "target_stance": active_stance, "intent": normalized}

    if preset == "stretch":
        settled_target_deg = _resolve_spatial_deg_fast(
            manifold,
            base_anchor,
            translation_mm=(cdx, cdy, cdz),
            rotation_deg=(cr, -cp, cy),
            stance_width_deg=cwid,
            live_body=live_body,
        )
        if active_stance == "sit":
            stretch_raw = list(SIT_ANGLES_DEG)
            stretch_raw[6:12] = [-14.0, 44.0, 20.0, -14.0, 44.0, 20.0]
            stretch_deg = _project_angles_fast(manifold, stretch_raw, live_body=live_body)
            prog = [
                *_leading_face("stretch"),
                _pose_op(stretch_deg, max(45.0, speed_pct - 10.0)),
                _hold_op(hold_s if hold_s is not None else 0.9),
                _pose_op(settled_target_deg, speed_pct),
                *_trailing_face("sit"),
            ]
        else:
            stage1 = _project_angles_fast(
                manifold,
                [0.0, -18.0, -42.0, 0.0, -18.0, -42.0, 0.0, 48.0, 32.0, 0.0, 48.0, 32.0],
                live_body=live_body,
            )
            prog = [
                *_leading_face("stretch"),
                _pose_op(stage1, max(45.0, speed_pct - 10.0)),
                _hold_op(hold_s if hold_s is not None else 1.0),
                _pose_op(settled_target_deg, speed_pct),
                *_trailing_face(active_stance),
            ]
        return {"program": prog, "stance": current_stance, "target_stance": active_stance, "intent": normalized}

    raise ValueError(f"Unsupported motion intent preset: {preset}")


# ---------------------------------------------------------------------------
# C1 Cubic Hermite `via` Spline Coalescer & 50 Hz Trajectory Curve Compiler
# ---------------------------------------------------------------------------


def _fritsch_carlson_hermite_sample(
    knots_t: np.ndarray,
    knots_y: np.ndarray,
    sample_t: np.ndarray,
    *,
    zero_end_tangent: bool = True,
    start_tangent: np.ndarray | None = None,
) -> np.ndarray:
    """Evaluate monotone-clamped C1 cubic Hermite spline `(K, D) -> (T, D)` with non-zero `via` tangents."""
    k_cnt, dim = knots_y.shape
    if k_cnt == 1:
        return np.repeat(knots_y, len(sample_t), axis=0)
    dt = np.maximum(knots_t[1:] - knots_t[:-1], 1e-4)  # (K-1,)
    secants = (knots_y[1:] - knots_y[:-1]) / dt[:, None]  # (K-1, D)

    tangents = np.zeros_like(knots_y)
    if start_tangent is not None:
        s0 = secants[0]
        st_arr = np.asarray(start_tangent, dtype=np.float64)
        cap0 = np.maximum(3.0 * np.abs(s0), 15.0)
        tangents[0] = np.clip(st_arr, -cap0, cap0)
    # Zero start tangent from rest/previous hold; smooth Fritsch-Hyman harmonic mean at interior `via` knots
    if k_cnt > 2:
        d0 = secants[:-1]
        d1 = secants[1:]
        same_dir = (d0 * d1) > 1e-9
        dt0 = dt[:-1, None]
        dt1 = dt[1:, None]
        w1 = 2.0 * dt1 + dt0
        w2 = dt1 + 2.0 * dt0
        denom = np.where(same_dir, (w1 / np.where(same_dir, d0, 1.0)) + (w2 / np.where(same_dir, d1, 1.0)), 1.0)
        harm = np.where(same_dir, (w1 + w2) / denom, 0.0)
        # Fritsch-Carlson 3x secant magnitude cap prevents overshoot
        max_mag = 3.0 * np.minimum(np.abs(d0), np.abs(d1))
        tangents[1:-1] = np.clip(harm, -max_mag, max_mag)
    if not zero_end_tangent:
        tangents[-1] = 0.35 * secants[-1]

    seg_idx = np.clip(np.searchsorted(knots_t, sample_t, side="right") - 1, 0, k_cnt - 2)
    h = dt[seg_idx][:, None]
    u = np.clip((sample_t - knots_t[seg_idx]) / dt[seg_idx], 0.0, 1.0)[:, None]
    u2 = u * u
    u3 = u2 * u
    h00 = 2.0 * u3 - 3.0 * u2 + 1.0
    h10 = u3 - 2.0 * u2 + u
    h01 = -2.0 * u3 + 3.0 * u2
    h11 = u3 - u2
    y0 = knots_y[seg_idx]
    y1 = knots_y[seg_idx + 1]
    m0 = tangents[seg_idx]
    m1 = tangents[seg_idx + 1]
    return h00 * y0 + h10 * h * m0 + h01 * y1 + h11 * h * m1


def _coalesce_via_pose_segments(
    raw_segments: list[dict],
    manifold: PoseManifold,
    *,
    live_body=None,
) -> list[dict]:
    """Coalesce consecutive `pose_goal` segments marked `via=True` (+ following pose_goal) into a C1 spline,
    and stitch `trajectory_goal` segments with `settle_end=False` (`paw_osc ... via`) directly into following
    `pose_goal` knots without dropping elevated limbs to the floor.

    Single non-`via` `pose_goal` segments remain untouched so fast early-settle behavior is 100% preserved.
    """
    fb = _fast_numpy_body(manifold.body if live_body is None else live_body)
    stand_ref = np.asarray(STAND_ANGLES_DEG, dtype=np.float64)
    out: list[dict] = []
    i = 0
    n = len(raw_segments)
    while i < n:
        seg = raw_segments[i]
        if seg["kind"] == "trajectory_goal" and not seg.get("settle_end", True) and (i + 1) < n and raw_segments[i + 1]["kind"] == "pose_goal":
            chain: list[dict] = []
            j = i + 1
            while j < n and raw_segments[j]["kind"] == "pose_goal":
                chain.append(raw_segments[j])
                if not raw_segments[j].get("via", False):
                    j += 1
                    break
                j += 1
            next_is_traj = j < n and raw_segments[j]["kind"] == "trajectory_goal"
            settle_end = (not bool(chain[-1].get("via", False))) or (not next_is_traj)
            base_frames_deg = np.asarray(seg["frames_deg"], dtype=np.float64)
            base_frames_foot = np.asarray(seg["frames_foot_norm"], dtype=np.float64)
            base_frames_sup = np.asarray(seg["frames_support"], dtype=np.float64)
            dt_s = float(seg.get("dt_s", 0.02))
            start_vel = (
                (base_frames_deg[-1] - base_frames_deg[-2]) / max(1e-4, dt_s)
                if len(base_frames_deg) >= 2
                else np.zeros(12, dtype=np.float64)
            )
            knots_list = [base_frames_deg[-1].copy()]
            t_list = [0.0]
            seg_supports: list[list[float]] = []
            t_acc = 0.0
            max_spd = float(seg["speed_scale"])
            for c_seg in chain:
                g_arr = np.asarray(c_seg["goal_deg"], dtype=np.float64)
                delta_max = float(np.amax(np.abs(g_arr - knots_list[-1])))
                spd = float(c_seg["speed_scale"])
                max_spd = max(max_spd, spd)
                travel_deg_s = max(55.0, 260.0 * spd)
                dt_seg = max(0.16, min(2.20, delta_max / travel_deg_s + 0.06))
                t_acc += dt_seg
                knots_list.append(g_arr)
                t_list.append(t_acc)
                seg_supports.append(list(c_seg["leg_support"]))

            knots_t = np.asarray(t_list, dtype=np.float64)
            knots_y = np.stack(knots_list, axis=0)
            num_tail = max(2, int(math.ceil(t_acc / dt_s)) + 1)
            sample_t = np.linspace(0.0, t_acc, num_tail, dtype=np.float64)
            raw_tail = _fritsch_carlson_hermite_sample(
                knots_t,
                knots_y,
                sample_t,
                zero_end_tangent=settle_end,
                start_tangent=start_vel,
            )
            q_anchor_43, _ = _anchor_state_fast(fb, base_frames_deg[-1].tolist())
            tail_deg, tail_foot = _project_frames_batch_fast(fb, raw_tail, q_anchor_43=q_anchor_43)
            sub_idx = np.clip(np.searchsorted(knots_t, sample_t, side="right") - 1, 0, len(seg_supports) - 1)
            tail_sup = np.asarray(seg_supports, dtype=np.float64)[sub_idx]

            merged_deg = np.vstack([base_frames_deg, tail_deg[1:]])
            merged_foot = np.vstack([base_frames_foot, tail_foot[1:]])
            merged_sup = np.vstack([base_frames_sup, tail_sup[1:]])
            is_stand_end = bool(np.amax(np.abs(merged_deg[-1] - stand_ref)) <= 1.5)
            out.append(
                {
                    "kind": "trajectory_goal",
                    "index": seg["index"],
                    "end_index": chain[-1]["index"],
                    "action": chain[-1]["action"],
                    "actions": list(seg.get("actions", [seg["action"]])) + [c["action"] for c in chain],
                    "start_deg": list(seg["start_deg"]),
                    "frames_deg": merged_deg,
                    "frames_foot_norm": merged_foot,
                    "frames_support": merged_sup,
                    "dt_s": dt_s,
                    "duration_s": float((len(merged_deg) - 1) * dt_s),
                    "speed_scale": max_spd,
                    "end_deg": merged_deg[-1].tolist(),
                    "end_foot_norm": merged_foot[-1].tolist(),
                    "end_support": merged_sup[-1].tolist(),
                    "settle_end": settle_end,
                    "is_stand": is_stand_end,
                }
            )
            i = j
            continue

        if seg["kind"] != "pose_goal" or not seg.get("via", False):
            out.append(seg)
            i += 1
            continue

        chain = [seg]
        j = i + 1
        while j < n and raw_segments[j]["kind"] == "pose_goal":
            chain.append(raw_segments[j])
            if not raw_segments[j].get("via", False):
                j += 1
                break
            j += 1

        # Build C1 cubic Hermite spline across `[start_deg, chain[0].goal_deg, ..., chain[-1].goal_deg]`
        next_is_traj = j < n and raw_segments[j]["kind"] == "trajectory_goal"
        settle_end = (not bool(chain[-1].get("via", False))) or (not next_is_traj)
        knots_list = [np.asarray(chain[0]["start_deg"], dtype=np.float64)]
        t_list = [0.0]
        seg_supports: list[list[float]] = []
        t_acc = 0.0
        max_spd = 0.15
        for c_seg in chain:
            g_arr = np.asarray(c_seg["goal_deg"], dtype=np.float64)
            delta_max = float(np.amax(np.abs(g_arr - knots_list[-1])))
            spd = float(c_seg["speed_scale"])
            max_spd = max(max_spd, spd)
            travel_deg_s = max(55.0, 260.0 * spd)
            dt_seg = max(0.16, min(2.20, delta_max / travel_deg_s + 0.06))
            t_acc += dt_seg
            knots_list.append(g_arr)
            t_list.append(t_acc)
            seg_supports.append(list(c_seg["leg_support"]))

        knots_t = np.asarray(t_list, dtype=np.float64)
        knots_y = np.stack(knots_list, axis=0)
        dt_s = 0.02
        num_frames = max(2, int(math.ceil(t_acc / dt_s)) + 1)
        sample_t = np.linspace(0.0, t_acc, num_frames, dtype=np.float64)
        raw_frames = _fritsch_carlson_hermite_sample(
            knots_t,
            knots_y,
            sample_t,
            zero_end_tangent=settle_end,
        )
        q_anchor_43, _ = _anchor_state_fast(fb, chain[0]["start_deg"])
        frames_deg, frames_foot = _project_frames_batch_fast(fb, raw_frames, q_anchor_43=q_anchor_43)

        sub_idx = np.clip(np.searchsorted(knots_t, sample_t, side="right") - 1, 0, len(seg_supports) - 1)
        sup_table = np.asarray(seg_supports, dtype=np.float64)
        frames_sup = sup_table[sub_idx]

        end_deg = frames_deg[-1].tolist()
        end_foot = frames_foot[-1].tolist()
        end_sup = list(seg_supports[-1])
        is_stand_end = bool(np.amax(np.abs(frames_deg[-1] - stand_ref)) <= 1.5)
        out.append(
            {
                "kind": "trajectory_goal",
                "index": chain[0]["index"],
                "end_index": chain[-1]["index"],
                "action": chain[-1]["action"],
                "actions": [c["action"] for c in chain],
                "start_deg": list(chain[0]["start_deg"]),
                "frames_deg": frames_deg,
                "frames_foot_norm": frames_foot,
                "frames_support": frames_sup,
                "dt_s": dt_s,
                "duration_s": float(t_acc),
                "speed_scale": max_spd,
                "end_deg": end_deg,
                "end_foot_norm": end_foot,
                "end_support": end_sup,
                "settle_end": settle_end,
                "is_stand": is_stand_end,
            }
        )
        i = j
    return out


def _legs_from_dsl_token(token: str) -> list[int]:
    mapping = {
        "rl": [0],
        "rr": [1],
        "fl": [2],
        "fr": [3],
        "rear_left": [0],
        "rear_right": [1],
        "front_left": [2],
        "front_right": [3],
        "front": [2, 3],
    }
    if token not in mapping:
        raise ValueError(f"Unsupported leg target '{token}'")
    return mapping[token]


def _compile_curve_spec_segment(
    spec: dict,
    *,
    index: int,
    action: dict,
    start_deg: list[float],
    speed_scale: float,
    manifold: PoseManifold,
    live_body=None,
) -> dict:
    """Vectorized < 0.5 ms 50 Hz closed-chain trajectory compiler for `knead`, `paw_osc`, `limb_cycle`, and `groove`."""
    fb = _fast_numpy_body(manifold.body if live_body is None else live_body)
    pivot = getattr(manifold, "_pivot_np", None)
    if pivot is None:
        pivot = np.asarray(
            manifold.geometry.get("continuous_walk", {}).get("body_rotation_pivot_mm", [0.0, 0.0, 65.0]),
            dtype=np.float64,
        )
        setattr(manifold, "_pivot_np", pivot)

    dt_s = 0.02
    kind = str(spec["kind"])
    stance = str(spec.get("stance", "stand"))
    base_deg = list(spec.get("base_deg", STAND_ANGLES_DEG))
    wid = float(spec.get("wid", 0.0))
    q_anchor_43, feet_base_43 = _anchor_state_fast(fb, base_deg)
    feet_43 = feet_base_43.copy()
    if abs(wid) > 1e-6:
        feet_43[:, 1] += _LEG_Y_SIGNS * (70.0 * math.sin(math.radians(wid)))

    base_tx = float(spec.get("dx", 0.0))
    base_ty = float(spec.get("dy", 0.0))
    base_tz = float(spec.get("dz", 0.0))
    base_rx = float(spec.get("roll", 0.0))
    base_ry = -float(spec.get("pitch", 0.0))
    base_rz = float(spec.get("yaw", 0.0))
    settle_end = not bool(spec.get("via", False))

    def _body_transform_batch(
        tx_a: np.ndarray,
        ty_a: np.ndarray,
        tz_a: np.ndarray,
        rx_deg_a: np.ndarray,
        ry_deg_a: np.ndarray,
        rz_deg_a: np.ndarray,
        foot_deltas: np.ndarray | None = None,
    ) -> np.ndarray:
        t_cnt = len(tx_a)
        rx = np.deg2rad(rx_deg_a)
        ry = np.deg2rad(ry_deg_a)
        rz = np.deg2rad(rz_deg_a)
        cx, sx = np.cos(rx), np.sin(rx)
        cy, sy = np.cos(ry), np.sin(ry)
        cz, sz = np.cos(rz), np.sin(rz)
        # World foot = feet_43 + foot_deltas; desired_body_foot = pivot + R^T @ (world_foot - T - pivot)
        wf = np.broadcast_to(feet_43[None, ...], (t_cnt, 4, 3)).copy()
        if foot_deltas is not None:
            wf += foot_deltas
        tr = np.stack((tx_a, ty_a, tz_a), axis=-1)[:, None, :]
        diff = wf - tr - pivot[None, None, :]
        r00 = cz * cy
        r01 = cz * sy * sx - sz * cx
        r02 = cz * sy * cx + sz * sx
        r10 = sz * cy
        r11 = sz * sy * sx + cz * cx
        r12 = sz * sy * cx - cz * sx
        r20 = -sy
        r21 = cy * sx
        r22 = cy * cx
        # diff @ R (since (R^T @ v^T)^T == v @ R)
        dx_d, dy_d, dz_d = diff[..., 0], diff[..., 1], diff[..., 2]
        out_x = pivot[0] + dx_d * r00[:, None] + dy_d * r10[:, None] + dz_d * r20[:, None]
        out_y = pivot[1] + dx_d * r01[:, None] + dy_d * r11[:, None] + dz_d * r21[:, None]
        out_z = pivot[2] + dx_d * r02[:, None] + dy_d * r12[:, None] + dz_d * r22[:, None]
        return np.stack((out_x, out_y, out_z), axis=-1)

    if kind == "knead":
        amp = max(4.0, min(34.0, float(spec.get("amp", 16.0))))
        cycles = max(1, min(10, int(spec.get("n", 3))))
        hz = max(0.4, min(3.0, float(spec.get("hz", 1.5))))
        ramp_s = 0.18
        active_s = cycles / hz
        total_s = ramp_s + active_s + ramp_s
        t_cnt = max(4, int(math.ceil(total_s / dt_s)) + 1)
        t = np.linspace(0.0, total_s, t_cnt, dtype=np.float64)
        env = np.ones_like(t)
        in_m = t < ramp_s
        out_m = t > (ramp_s + active_s)
        env[in_m] = 0.5 * (1.0 - np.cos(math.pi * t[in_m] / ramp_s))
        env[out_m] = 0.5 * (1.0 + np.cos(math.pi * (t[out_m] - ramp_s - active_s) / ramp_s))

        tau = np.clip(t - ramp_s, 0.0, active_s)
        phase = 2.0 * math.pi * hz * tau
        sin_p = np.sin(phase)
        cos_p = np.cos(phase)
        lift_fl = (np.maximum(0.0, sin_p) ** 1.15) * amp * env
        lift_fr = (np.maximum(0.0, -sin_p) ** 1.15) * amp * env
        curl_fl = 0.30 * amp * np.maximum(0.0, sin_p) * cos_p * env
        curl_fr = -0.30 * amp * np.maximum(0.0, -sin_p) * cos_p * env

        dy_amp = min(9.5, 0.48 * amp) if stance != "sit" else min(8.0, 0.42 * amp)
        dx_bias = -6.0 if stance != "sit" else -1.5
        # Automatic rearward dx coupling when dz < -10 mm
        dz_couple_dx = min(0.0, (base_tz + 10.0) * 0.7) if base_tz < -10.0 else 0.0
        tx_a = np.full(t_cnt, base_tx + dz_couple_dx) + dx_bias * env
        ty_a = np.full(t_cnt, base_ty) - dy_amp * sin_p * env
        tz_a = np.full(t_cnt, base_tz)
        rx_a = np.full(t_cnt, base_rx) + 2.2 * sin_p * env
        ry_a = np.full(t_cnt, base_ry)
        rz_a = np.full(t_cnt, base_rz)

        f_delta = np.zeros((t_cnt, 4, 3), dtype=np.float64)
        f_delta[:, 2, 0] = curl_fl
        f_delta[:, 2, 2] = lift_fl
        f_delta[:, 3, 0] = curl_fr
        f_delta[:, 3, 2] = lift_fr

        desired = _body_transform_batch(tx_a, ty_a, tz_a, rx_a, ry_a, rz_a, f_delta)
        frames_sup = np.ones((t_cnt, 4), dtype=np.float64)
        frames_sup[lift_fl > 1.5, 2] = 0.0
        frames_sup[lift_fr > 1.5, 3] = 0.0

    elif kind == "paw_osc":
        leg_indices = [int(i) for i in spec["leg_indices"]]
        cx_o, cy_o, cz_o = [float(v) for v in spec.get("center_mm", [24.0, 0.0, 32.0])]
        ox, oy, oz = [float(v) for v in spec.get("osc_mm", [8.0, 8.0, 3.0])]
        phase_mode = str(spec.get("phase", "circle"))
        cycles = max(1, min(10, int(spec.get("n", 3))))
        hz = max(0.4, min(3.2, float(spec.get("hz", 1.5))))
        return_base = settle_end
        entry_s = 0.24
        osc_s = cycles / hz
        exit_s = 0.22 if return_base else 0.0
        total_s = entry_s + osc_s + exit_s
        t_cnt = max(4, int(math.ceil(total_s / dt_s)) + 1)
        t = np.linspace(0.0, total_s, t_cnt, dtype=np.float64)

        lift_env = np.ones_like(t)
        m_in = t < entry_s
        lift_env[m_in] = 0.5 * (1.0 - np.cos(math.pi * t[m_in] / entry_s))
        if return_base:
            m_out = t > (entry_s + osc_s)
            lift_env[m_out] = 0.5 * (1.0 + np.cos(math.pi * (t[m_out] - entry_s - osc_s) / exit_s))

        osc_env = np.zeros_like(t)
        m_act = (t >= entry_s) & (t <= entry_s + osc_s)
        tau = t[m_act] - entry_s
        # Smooth 0.10 s fade-in/out on orbital oscillation radius
        taper = np.minimum(1.0, np.minimum(tau / 0.08, (osc_s - tau) / 0.08))
        osc_env[m_act] = np.clip(taper, 0.0, 1.0)
        theta = 2.0 * math.pi * hz * np.clip(t - entry_s, 0.0, osc_s)

        # Tripod CoM brace on support legs
        if len(leg_indices) == 1:
            li = leg_indices[0]
            dx_b = (-8.0 if li >= 2 else 8.0) if stance != "sit" else -2.0
            dy_b = -8.5 if li in (0, 2) else 8.5
            dy_wave = np.full(t_cnt, dy_b) * lift_env
        else:
            dx_b = -10.0 if stance != "sit" else -3.0
            dy_wave = (-8.0 * np.sin(theta) * osc_env) if phase_mode == "alt" else np.zeros(t_cnt)

        dz_couple_dx = min(0.0, (base_tz + 10.0) * 0.7) if base_tz < -10.0 else 0.0
        tx_a = np.full(t_cnt, base_tx + dz_couple_dx) + dx_b * lift_env
        ty_a = np.full(t_cnt, base_ty) + dy_wave
        tz_a = np.full(t_cnt, base_tz)
        rx_a = np.full(t_cnt, base_rx)
        ry_a = np.full(t_cnt, base_ry)
        rz_a = np.full(t_cnt, base_rz)

        f_delta = np.zeros((t_cnt, 4, 3), dtype=np.float64)
        frames_sup = np.ones((t_cnt, 4), dtype=np.float64)
        for k_ord, li in enumerate(leg_indices):
            ph_off = math.pi if (phase_mode == "alt" and k_ord == 1) else 0.0
            th_i = theta + ph_off
            y_mirror = -1.0 if (len(leg_indices) > 1 and li in (1, 3)) else 1.0
            if phase_mode == "circle":
                dx_o = ox * np.cos(th_i) * osc_env
                dy_o = y_mirror * oy * np.sin(th_i) * osc_env
                dz_o = oz * np.sin(th_i) * osc_env
            else:
                s_i = np.sin(th_i) * osc_env
                dx_o = ox * s_i
                dy_o = y_mirror * oy * s_i
                dz_o = oz * s_i
            if phase_mode == "alt" and len(leg_indices) > 1 and stance != "sit":
                # Keep one front paw grounded at a time when standing/crouching in `alt` mode
                alt_gate = np.maximum(0.0, np.sin(th_i))
                f_delta[:, li, 0] = (cx_o * alt_gate + dx_o) * lift_env
                f_delta[:, li, 1] = (y_mirror * cy_o * alt_gate + dy_o) * lift_env
                f_delta[:, li, 2] = np.maximum(0.0, cz_o * alt_gate + dz_o) * lift_env
                frames_sup[f_delta[:, li, 2] > 1.0, li] = 0.0
            else:
                f_delta[:, li, 0] = cx_o * lift_env + dx_o
                f_delta[:, li, 1] = y_mirror * cy_o * lift_env + dy_o
                f_delta[:, li, 2] = cz_o * lift_env + dz_o
                frames_sup[lift_env > 0.08, li] = 0.0

        desired = _body_transform_batch(tx_a, ty_a, tz_a, rx_a, ry_a, rz_a, f_delta)

    elif kind == "limb_cycle":
        verb = str(spec["verb"])
        leg_indices = [int(i) for i in spec["leg_indices"]]
        cycles = max(1, min(10, int(spec.get("n", 2))))
        hz = max(0.4, min(3.4, float(spec.get("hz", 1.8))))
        amp = float(spec.get("amp", 22.0 if verb in ("wave", "stomp") else (18.0 if verb == "tap" else 20.0)))
        x_off = float(spec.get("x", 22.0 if verb in ("wave", "tap", "scratch") else 10.0))
        y_off = float(spec.get("y", 0.0))
        if "z" in spec:
            z_off = float(spec["z"])
        elif verb == "wave":
            z_off = 50.0
        elif verb == "stomp":
            z_off = max(12.0, min(64.0, 1.55 * amp))
        elif verb == "tap":
            z_off = max(6.0, min(54.0, amp))
        else:
            z_off = 18.0

        # Seated wave uses the proven native seated front-shoulder sweep around elevated carrier/crank
        if verb == "wave" and stance == "sit" and all(li >= 2 for li in leg_indices):
            entry_s, exit_s = 0.24, 0.24
            osc_s = cycles / hz
            total_s = entry_s + osc_s + exit_s
            t_cnt = max(4, int(math.ceil(total_s / dt_s)) + 1)
            t = np.linspace(0.0, total_s, t_cnt, dtype=np.float64)
            env = np.ones_like(t)
            m_in = t < entry_s
            m_out = t > (entry_s + osc_s)
            env[m_in] = 0.5 * (1.0 - np.cos(math.pi * t[m_in] / entry_s))
            env[m_out] = 0.5 * (1.0 + np.cos(math.pi * (t[m_out] - entry_s - osc_s) / exit_s))
            osc_e = np.where((t >= entry_s) & (t <= entry_s + osc_s), 1.0, 0.0)
            theta = 2.0 * math.pi * hz * np.clip(t - entry_s, 0.0, osc_s)
            raw_frames = np.repeat(np.asarray(base_deg, dtype=np.float64)[None, :], t_cnt, axis=0)
            frames_sup = np.ones((t_cnt, 4), dtype=np.float64)
            for k_ord, li in enumerate(leg_indices):
                base_sh, base_ca, base_cr = base_deg[li * 3 : li * 3 + 3]
                sh_wave = -18.0 + min(22.0, amp) * np.sin(theta + (math.pi if k_ord == 1 else 0.0)) * osc_e
                raw_frames[:, li * 3 + 0] = base_sh + (sh_wave - base_sh) * env
                raw_frames[:, li * 3 + 1] = base_ca + (45.0 - base_ca) * env
                raw_frames[:, li * 3 + 2] = base_cr + (14.0 - base_cr) * env
                frames_sup[env > 0.08, li] = 0.0
            frames_deg, frames_foot = _project_frames_batch_fast(fb, raw_frames, q_anchor_43=q_anchor_43)
            return {
                "kind": "trajectory_goal",
                "index": index,
                "end_index": index,
                "action": action,
                "actions": [action],
                "start_deg": list(start_deg),
                "frames_deg": frames_deg,
                "frames_foot_norm": frames_foot,
                "frames_support": frames_sup,
                "dt_s": dt_s,
                "duration_s": float(total_s),
                "speed_scale": max(0.20, speed_scale),
                "end_deg": frames_deg[-1].tolist(),
                "end_foot_norm": frames_foot[-1].tolist(),
                "end_support": frames_sup[-1].tolist(),
                "settle_end": settle_end,
                "is_stand": False,
            }

        entry_s = 0.18
        osc_s = cycles / hz
        exit_s = 0.18 if settle_end else 0.0
        total_s = entry_s + osc_s + exit_s
        t_cnt = max(4, int(math.ceil(total_s / dt_s)) + 1)
        t = np.linspace(0.0, total_s, t_cnt, dtype=np.float64)
        env = np.ones_like(t)
        m_in = t < entry_s
        env[m_in] = 0.5 * (1.0 - np.cos(math.pi * t[m_in] / entry_s))
        if settle_end:
            m_out = t > (entry_s + osc_s)
            env[m_out] = 0.5 * (1.0 + np.cos(math.pi * (t[m_out] - entry_s - osc_s) / exit_s))

        tau = np.clip(t - entry_s, 0.0, osc_s)
        m_act = (t >= entry_s) & (t <= entry_s + osc_s)
        theta = 2.0 * math.pi * hz * tau

        if len(leg_indices) == 1:
            li = leg_indices[0]
            dx_b = (-8.5 if li >= 2 else 8.5) if stance != "sit" else -2.0
            dy_b = -9.0 if li in (0, 2) else 9.0
            dy_a = np.full(t_cnt, base_ty) + dy_b * env
        else:
            # Dual `front` stomp/tap/scratch alternates FL and FR cleanly so 3 feet stay grounded!
            dx_b = -8.0 if stance != "sit" else -2.0
            dy_a = np.full(t_cnt, base_ty) - 8.5 * np.sin(theta) * env

        dz_couple_dx = min(0.0, (base_tz + 10.0) * 0.7) if base_tz < -10.0 else 0.0
        tx_a = np.full(t_cnt, base_tx + dz_couple_dx) + dx_b * env
        tz_a = np.full(t_cnt, base_tz)
        rx_a = np.full(t_cnt, base_rx)
        ry_a = np.full(t_cnt, base_ry)
        rz_a = np.full(t_cnt, base_rz)

        f_delta = np.zeros((t_cnt, 4, 3), dtype=np.float64)
        frames_sup = np.ones((t_cnt, 4), dtype=np.float64)
        for k_ord, li in enumerate(leg_indices):
            ph_shift = 0.5 if (len(leg_indices) > 1 and k_ord == 1) else 0.0
            cyc_u = np.mod(hz * tau + ph_shift, 1.0)
            y_sign = 1.0 if li in (0, 2) else -1.0
            if verb == "wave":
                osc_mask = np.where(m_act, 1.0, 0.0)
                f_delta[:, li, 0] = x_off * env
                f_delta[:, li, 1] = (y_sign * 16.0 + y_off) * env + min(24.0, amp) * np.sin(
                    theta + ph_shift * 2.0 * math.pi
                ) * osc_mask
                f_delta[:, li, 2] = z_off * env
                frames_sup[env > 0.08, li] = 0.0
            elif verb == "stomp":
                # Asymmetric raise (0..0.62) -> rapid power strike (0.62..0.82) -> impact plant (0.82..1.0)
                lift_u = np.where(
                    cyc_u < 0.62,
                    np.sin(math.pi * (cyc_u / 0.62) * 0.5) ** 1.1,
                    np.where(cyc_u < 0.82, 0.5 * (1.0 + np.cos(math.pi * (cyc_u - 0.62) / 0.20)), 0.0),
                )
                dip_mag = max(1.2, min(4.8, 0.075 * z_off))
                strike_dip = np.where((cyc_u >= 0.78) & (cyc_u <= 0.94), -dip_mag * np.sin(math.pi * (cyc_u - 0.78) / 0.16), 0.0)
                act_gate = np.where(m_act, 1.0, 0.0)
                f_delta[:, li, 0] = x_off * lift_u * act_gate
                f_delta[:, li, 1] = y_off * lift_u * act_gate
                f_delta[:, li, 2] = max(10.0, z_off) * lift_u * act_gate
                tz_a += strike_dip * act_gate
                frames_sup[f_delta[:, li, 2] > 1.2, li] = 0.0
            elif verb == "tap":
                lift_u = np.maximum(0.0, np.sin(2.0 * math.pi * cyc_u))
                act_gate = np.where(m_act, 1.0, 0.0)
                f_delta[:, li, 0] = x_off * env
                f_delta[:, li, 1] = y_off * env
                f_delta[:, li, 2] = max(6.0, z_off) * lift_u * act_gate
                frames_sup[(env > 0.12) & (act_gate > 0.0), li] = 0.0
            else:  # scratch: D-shaped reach forward+up -> skim floor rearward!
                th_c = 2.0 * math.pi * cyc_u
                act_gate = np.where(m_act, 1.0, 0.0)
                reach_x = x_off + min(26.0, amp) * np.cos(th_c)
                skim_z = np.where(np.sin(th_c) >= 0.0, max(10.0, z_off) * np.sin(th_c) + 3.0, 3.0)
                f_delta[:, li, 0] = reach_x * act_gate * env
                f_delta[:, li, 1] = y_off * act_gate * env
                f_delta[:, li, 2] = skim_z * act_gate * env
                # Critical: keep leg_support = 0.0 during the 3 mm floor-skimming stroke!
                frames_sup[(act_gate > 0.0) & (env > 0.10), li] = 0.0

        desired = _body_transform_batch(tx_a, dy_a, tz_a, rx_a, ry_a, rz_a, f_delta)

    elif kind == "groove":
        g_kind = str(spec["groove"])
        cycles = max(1, min(10, int(spec.get("n", 3))))
        default_hz_map = {
            "wag": 2.2,
            "wiggle": 2.0,
            "bounce": 1.8,
            "sway": 1.1,
            "shiver": 3.4,
            "breathe": 0.65,
            "nod": 1.6,
            "headshake": 1.8,
        }
        default_amp_map = {
            "wag": 12.0,
            "wiggle": 9.0,
            "bounce": 11.0,
            "sway": 11.0,
            "shiver": 4.0,
            "breathe": 8.0,
            "nod": 8.5,
            "headshake": 13.0,
        }
        hz = max(0.35, min(3.8, float(spec.get("hz", default_hz_map.get(g_kind, 1.8)))))
        amp = max(1.5, min(24.0, float(spec.get("amp", default_amp_map.get(g_kind, 10.0)))))
        osc_s = cycles / hz
        t_cnt = max(4, int(math.ceil(osc_s / dt_s)) + 1)
        t = np.linspace(0.0, osc_s, t_cnt, dtype=np.float64)
        theta = 2.0 * math.pi * hz * t
        taper = np.minimum(1.0, np.minimum(t / 0.12, (osc_s - t) / 0.12))
        env = np.clip(taper, 0.0, 1.0)
        s = np.sin(theta) * env
        c = np.cos(theta) * env

        tx_a = np.full(t_cnt, base_tx)
        ty_a = np.full(t_cnt, base_ty)
        tz_a = np.full(t_cnt, base_tz)
        rx_a = np.full(t_cnt, base_rx)
        ry_a = np.full(t_cnt, base_ry)
        rz_a = np.full(t_cnt, base_rz)

        if g_kind == "wag":
            rz_a += min(18.0, amp) * s
            ty_a -= min(14.0, 0.75 * amp) * s
        elif g_kind == "wiggle":
            rx_a += min(13.0, amp) * s
            rz_a += min(15.0, 0.85 * amp) * np.sin(theta + 0.5 * math.pi) * env
            ty_a += min(12.0, 0.6 * amp) * s
        elif g_kind == "bounce":
            tz_a += min(16.0, amp) * s
            ry_a -= min(8.0, 0.35 * amp) * s
        elif g_kind == "sway":
            ty_a += min(18.0, 1.15 * amp) * s
            rx_a += min(11.0, 0.45 * amp) * s
        elif g_kind == "shiver":
            rz_a += min(6.5, amp) * s
            rx_a += min(4.5, 0.7 * amp) * c
        elif g_kind == "breathe":
            breath = 0.5 * (1.0 - np.cos(theta))
            tz_a += min(10.0, 0.65 * amp) * breath
            ry_a -= min(6.0, 0.35 * amp) * breath
        elif g_kind == "nod":
            ry_a += min(14.0, amp) * s
            tz_a -= min(6.0, 0.3 * amp) * s
        elif g_kind == "headshake":
            rz_a += min(18.0, amp) * s

        # Dynamic rearward dx coupling whenever tz dips below -10 mm (e.g. deep bounce trough)
        if stance != "prone":
            tx_a += np.where(tz_a < -10.0, np.maximum(-20.0, (tz_a + 10.0) * 0.75), 0.0)
        desired = _body_transform_batch(tx_a, ty_a, tz_a, rx_a, ry_a, rz_a)
        frames_sup = np.ones((t_cnt, 4), dtype=np.float64)
    elif kind == "shrug":
        settled_arr = np.asarray(spec["settled_deg"], dtype=np.float64)
        shrug_arr = np.asarray(spec["shrug_deg"], dtype=np.float64)
        cycles = max(1, min(10, int(spec.get("n", 2))))
        hz = max(0.45, min(3.2, float(spec.get("hz", 1.6))))
        total_s = cycles / hz if settle_end else ((cycles - 0.5) / hz)
        t_cnt = max(4, int(math.ceil(total_s / dt_s)) + 1)
        t = np.linspace(0.0, total_s, t_cnt, dtype=np.float64)
        pulse_u = 0.5 * (1.0 - np.cos(2.0 * math.pi * hz * t))
        raw_frames = settled_arr[None, :] + pulse_u[:, None] * (shrug_arr - settled_arr)[None, :]
        frames_deg, frames_foot = _project_frames_batch_fast(fb, raw_frames, q_anchor_43=q_anchor_43)
        frames_sup = np.ones((t_cnt, 4), dtype=np.float64)
        stand_ref = np.asarray(STAND_ANGLES_DEG, dtype=np.float64)
        return {
            "kind": "trajectory_goal",
            "index": index,
            "end_index": index,
            "action": action,
            "actions": [action],
            "start_deg": list(start_deg),
            "frames_deg": frames_deg,
            "frames_foot_norm": frames_foot,
            "frames_support": frames_sup,
            "dt_s": dt_s,
            "duration_s": float((len(frames_deg) - 1) * dt_s),
            "speed_scale": max(0.20, speed_scale),
            "end_deg": frames_deg[-1].tolist(),
            "end_foot_norm": frames_foot[-1].tolist(),
            "end_support": [1.0, 1.0, 1.0, 1.0],
            "settle_end": settle_end,
            "is_stand": bool(np.amax(np.abs(frames_deg[-1] - stand_ref)) <= 1.5),
        }
    else:
        raise ValueError(f"Unsupported curve_spec kind: {kind}")

    use_elevated_arc = kind in ("paw_osc", "limb_cycle")
    q_dec = _decode_local_feet_batch_fast(fb, desired, q_anchor_43, elevated_front_arc=use_elevated_arc).reshape(-1, 4, 3)
    pts_c, _ = fb.forward(q_dec)
    frames_foot = np.clip((pts_c - fb.origin[None, ...]) / fb.scale[None, ...], -1.0, 1.0).reshape(-1, 12)
    frames_deg = np.rad2deg(q_dec.reshape(-1, 12))

    # Smooth entry handoff when entering `paw_osc` / `limb_cycle` from an already-lifted `paw ... via` pose
    start_arr = np.asarray(start_deg, dtype=np.float64)
    if len(frames_deg) >= 4 and float(np.amax(np.abs(start_arr - frames_deg[0]))) > 2.0 and kind == "paw_osc":
        total_dur = (len(frames_deg) - 1) * dt_s
        blend_s = min(0.24, 0.45 * total_dur)
        n_blend = max(2, min(len(frames_deg), int(round(blend_s / dt_s)) + 1))
        alpha_b = 0.5 * (1.0 - np.cos(np.linspace(0.0, math.pi, n_blend, dtype=np.float64)))[:, None]
        blended_raw = (1.0 - alpha_b) * start_arr[None, :] + alpha_b * frames_deg[:n_blend]
        b_deg, b_foot = _project_frames_batch_fast(fb, blended_raw, q_anchor_43=q_anchor_43)
        frames_deg[:n_blend] = b_deg
        frames_foot[:n_blend] = b_foot
        q_start_43 = np.deg2rad(start_arr.reshape(1, 4, 3))
        pts_st, _ = fb.forward(q_start_43)
        st_z = pts_st[0, :, 2]
        min_st_z = float(np.amin(st_z))
        for li in range(4):
            if (st_z[li] - min_st_z) > 8.0:
                frames_sup[:n_blend, li] = 0.0

    stand_ref = np.asarray(STAND_ANGLES_DEG, dtype=np.float64)
    is_stand_end = bool(np.amax(np.abs(frames_deg[-1] - stand_ref)) <= 1.5)
    return {
        "kind": "trajectory_goal",
        "index": index,
        "end_index": index,
        "action": action,
        "actions": [action],
        "start_deg": list(start_deg),
        "frames_deg": frames_deg,
        "frames_foot_norm": frames_foot,
        "frames_support": frames_sup,
        "dt_s": dt_s,
        "duration_s": float((len(frames_deg) - 1) * dt_s),
        "speed_scale": max(0.20, speed_scale),
        "end_deg": frames_deg[-1].tolist(),
        "end_foot_norm": frames_foot[-1].tolist(),
        "end_support": frames_sup[-1].tolist(),
        "settle_end": settle_end,
        "is_stand": is_stand_end,
    }


def sample_goal_segment_at(
    seg: dict,
    elapsed_s: float,
    manifold: PoseManifold,
    *,
    hold_state: tuple[list[float], list[float], list[float]] | None = None,
    live_body=None,
) -> tuple[list[float], list[float], list[float], float]:
    """Sample `(goal_deg, goal_foot_norm, leg_support, speed_scale)` at `elapsed_s` for any compiled segment."""
    kind = seg["kind"]
    if kind == "pose_goal":
        return (
            list(seg["goal_deg"]),
            list(seg["goal_foot_norm"]),
            list(seg["leg_support"]),
            float(seg["speed_scale"]),
        )
    if kind == "trajectory_goal":
        frames_deg = seg["frames_deg"]
        frames_foot = seg["frames_foot_norm"]
        frames_sup = seg["frames_support"]
        n_frames = len(frames_deg)
        dt_s = float(seg.get("dt_s", 0.02))
        if elapsed_s >= seg["duration_s"] or n_frames <= 1:
            return (
                list(seg["end_deg"]),
                list(seg["end_foot_norm"]),
                list(seg["end_support"]),
                float(seg["speed_scale"]),
            )
        pos = max(0.0, min(float(n_frames - 1), elapsed_s / dt_s))
        i0 = int(pos)
        i1 = min(n_frames - 1, i0 + 1)
        alpha = pos - i0
        if alpha <= 1e-6 or i0 == i1:
            g_deg = frames_deg[i0].tolist()
            g_foot = frames_foot[i0].tolist()
        else:
            g_deg = ((1.0 - alpha) * frames_deg[i0] + alpha * frames_deg[i1]).tolist()
            g_foot = ((1.0 - alpha) * frames_foot[i0] + alpha * frames_foot[i1]).tolist()
        return g_deg, g_foot, frames_sup[i0].tolist(), float(seg["speed_scale"])
    if kind == "oscillate_goal":
        osc_dur = seg["cycles"] / seg["hz"]
        b_proj = manifold.body if live_body is None else live_body
        if elapsed_s < osc_dur:
            cand = list(seg["base_deg"])
            phase = 2.0 * math.pi * seg["hz"] * elapsed_s
            for j_idx, c_deg, a_deg in zip(seg["joint_indices"], seg["centers_deg"], seg["amplitudes_deg"]):
                cand[j_idx] = c_deg + a_deg * math.sin(phase)
            g_deg, g_foot = manifold.project_angles_deg(cand, body=b_proj)
        else:
            g_deg = list(seg["end_deg"])
            _, g_foot = manifold.project_angles_deg(g_deg, body=b_proj)
        return g_deg, g_foot, list(seg["leg_support"]), float(seg["speed_scale"])
    if kind == "hold":
        if hold_state is not None:
            return list(hold_state[0]), list(hold_state[1]), list(hold_state[2]), 0.5
        b_proj = manifold.body if live_body is None else live_body
        g_deg, g_foot = manifold.project_angles_deg(STAND_ANGLES_DEG, body=b_proj)
        return g_deg, g_foot, [1.0, 1.0, 1.0, 1.0], 0.5
    raise ValueError(f"Segment kind '{kind}' is not a 50 Hz continuous goal segment")


# ---------------------------------------------------------------------------
# `freestyle-dsl-v1` Flat Compositional Motion DSL Parser & < 2 ms Compiler
# ---------------------------------------------------------------------------

_DSL_STANCES = frozenset({"stand", "sit", "crouch", "rest", "lay_down"})
_DSL_LEGS = frozenset({"fl", "fr", "rl", "rr", "front"})
_DSL_FRONT_LEGS = frozenset({"fl", "fr", "front"})
_DSL_LEG_ALIASES = {"fl+fr": "front", "fr+fl": "front"}
_DSL_PHASES = frozenset({"sync", "alt", "circle"})
_DSL_GROOVES = frozenset({"wag", "wiggle", "bounce", "sway", "shiver", "breathe", "nod", "headshake"})
_DSL_PRONE_GROOVES = frozenset({"breathe", "nod", "shiver"})
_DSL_LIMB_VERBS = frozenset({"stomp", "tap", "wave", "scratch"})
_DSL_MACROS = frozenset({"bow", "stretch", "arch"})
_DSL_STEP_DIRS = frozenset({"fwd", "back", "left", "right", "turn_l", "turn_r"})
_DSL_STEP_TO_GAIT = {
    "fwd": "walk",
    "back": "backward",
    "left": "crab",
    "right": "crab_right",
    "turn_l": "left",
    "turn_r": "right",
}

_DSL_ALLOWED_KV: dict[str, frozenset[str]] = {
    "stance": frozenset({"spd"}),
    "crouch": frozenset({"dx", "dy", "dz", "yaw", "pitch", "roll", "wid", "spd"}),
    "lean": frozenset({"dx", "dy", "dz", "yaw", "pitch", "roll", "wid", "spd"}),
    "knead": frozenset({"amp", "n", "hz", "dz", "pitch", "spd"}),
    "paw": frozenset({"x", "y", "z", "ox", "oy", "oz", "pitch", "yaw", "roll", "dz", "n", "hz", "phase", "spd"}),
    "stir": frozenset({"x", "y", "z", "r", "pitch", "yaw", "n", "hz", "phase", "spd"}),
    "stomp": frozenset({"x", "y", "z", "amp", "n", "hz", "spd"}),
    "tap": frozenset({"x", "y", "z", "amp", "n", "hz", "spd"}),
    "wave": frozenset({"x", "y", "z", "amp", "n", "hz", "spd"}),
    "scratch": frozenset({"x", "y", "z", "amp", "n", "hz", "spd"}),
    "shrug": frozenset({"amp", "n", "spd"}),
    "groove": frozenset({"amp", "n", "hz", "spd"}),
    "bow": frozenset({"amp", "spd"}),
    "stretch": frozenset({"amp", "spd"}),
    "arch": frozenset({"amp", "spd"}),
    "step": frozenset({"n", "deg", "spd"}),
}
_DSL_ALLOWS_VIA = frozenset({"stance", "crouch", "lean", "paw", "shrug", "bow", "stretch", "arch"})


def _parse_dsl_float(raw: str, key: str, *, positive: bool = False) -> float:
    try:
        val = float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid numeric value '{raw}' for '{key}'") from exc
    if not math.isfinite(val):
        raise ValueError(f"Non-finite numeric value '{raw}' for '{key}'")
    if positive and val < 0.0:
        raise ValueError(f"Parameter '{key}' must be non-negative, got {val}")
    return val


def _parse_dsl_int(raw: str, key: str, *, lo: int = 1, hi: int = 10) -> int:
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid integer '{raw}' for '{key}'") from exc
    if not (lo <= val <= hi):
        raise ValueError(f"Parameter '{key}' must be in [{lo}, {hi}], got {val}")
    return val


def parse_freestyle_dsl(dsl_text: str) -> list[dict]:
    """Parse and strictly validate a `freestyle-dsl-v1` program matching `freestyle-dsl-v1.gbnf`."""
    if not isinstance(dsl_text, str) or not dsl_text.strip():
        raise ValueError("freestyle-dsl-v1 text must be a non-empty string")

    raw_clauses: list[str] = []
    for line in dsl_text.splitlines():
        stripped_line = line.strip()
        if not stripped_line or stripped_line.startswith("#"):
            continue
        for part in stripped_line.split(";"):
            clause = part.strip()
            if clause:
                raw_clauses.append(clause)
    if not raw_clauses:
        raise ValueError("freestyle-dsl-v1 program contains no statements")

    valid_faces = _valid_face_set()
    parsed: list[dict] = []
    for clause in raw_clauses:
        tokens = clause.split()
        cmd = tokens[0].lower()

        if cmd == "face":
            if len(tokens) != 2:
                raise ValueError(f"Invalid face statement '{clause}': expected 'face <expr>'")
            expr = tokens[1]
            if expr not in valid_faces:
                raise ValueError(f"Unsupported face expression in DSL: '{expr}'")
            parsed.append({"cmd": "face", "expr": expr})
            continue

        if cmd == "hold":
            if len(tokens) != 2:
                raise ValueError(f"Invalid hold statement '{clause}': expected 'hold [s=]<seconds>'")
            arg = tokens[1][2:] if tokens[1].startswith("s=") else tokens[1]
            sec = _parse_dsl_float(arg, "hold", positive=True)
            if sec <= 0.0 or sec > 15.0:
                raise ValueError(f"hold duration must be in (0, 15], got {sec}")
            parsed.append({"cmd": "hold", "seconds": sec})
            continue

        pos_idx = 1
        stmt: dict[str, object] = {"cmd": cmd}
        if cmd == "stance":
            if len(tokens) < 2 or tokens[1] not in _DSL_STANCES:
                raise ValueError(f"Invalid stance in '{clause}'")
            stmt["stance"] = tokens[1]
            pos_idx = 2
        elif cmd == "paw" or cmd in _DSL_LIMB_VERBS:
            leg_tok = _DSL_LEG_ALIASES.get(tokens[1].lower(), tokens[1].lower()) if len(tokens) >= 2 else ""
            if leg_tok not in _DSL_LEGS:
                raise ValueError(f"Invalid leg target in '{clause}'")
            stmt["leg"] = leg_tok
            pos_idx = 2
        elif cmd == "stir":
            leg_tok = _DSL_LEG_ALIASES.get(tokens[1].lower(), tokens[1].lower()) if len(tokens) >= 2 else ""
            if leg_tok not in _DSL_FRONT_LEGS:
                raise ValueError(f"Invalid front leg target in '{clause}'")
            stmt["leg"] = leg_tok
            pos_idx = 2
        elif cmd == "shrug":
            if len(tokens) >= 2 and "=" not in tokens[1] and tokens[1] != "via":
                leg_tok = _DSL_LEG_ALIASES.get(tokens[1].lower(), tokens[1].lower())
                if leg_tok not in _DSL_FRONT_LEGS:
                    raise ValueError(f"Invalid front leg target in '{clause}'")
                stmt["leg"] = leg_tok
                pos_idx = 2
            else:
                pos_idx = 1
        elif cmd == "step":
            dir_tok = tokens[1].lower() if len(tokens) >= 2 else ""
            if dir_tok not in _DSL_STEP_DIRS:
                raise ValueError(f"Invalid step direction in '{clause}'")
            stmt["step_dir"] = dir_tok
            pos_idx = 2
        elif cmd == "groove":
            if len(tokens) < 2 or tokens[1] not in _DSL_GROOVES:
                raise ValueError(f"Invalid groove kind in '{clause}'")
            stmt["groove"] = tokens[1]
            pos_idx = 2
        elif cmd == "knead":
            if len(tokens) >= 2 and _DSL_LEG_ALIASES.get(tokens[1].lower(), tokens[1].lower()) == "front":
                pos_idx = 2
            else:
                pos_idx = 1
        elif cmd in ("crouch", "lean") or cmd in _DSL_MACROS:
            pos_idx = 1
        else:
            raise ValueError(f"Unknown freestyle-dsl-v1 command '{cmd}' in '{clause}'")

        allowed_keys = _DSL_ALLOWED_KV[cmd]
        via = False
        kv: dict[str, object] = {}
        for tok in tokens[pos_idx:]:
            if tok == "via":
                if cmd not in _DSL_ALLOWS_VIA:
                    raise ValueError(f"'via' is not supported on '{cmd}'")
                via = True
                continue
            if "=" not in tok:
                raise ValueError(f"Unexpected token '{tok}' in '{clause}'")
            k, v = tok.split("=", 1)
            if cmd == "knead" and k == "z":
                k = "amp"
            if k not in allowed_keys:
                raise ValueError(f"Unsupported argument '{k}' for '{cmd}' in '{clause}'")
            if k in kv:
                raise ValueError(f"Duplicate argument '{k}' in '{clause}'")
            if k == "n":
                kv[k] = _parse_dsl_int(v, k, lo=1, hi=(6 if cmd == "step" else 10))
            elif k == "deg":
                if stmt.get("step_dir") not in ("turn_l", "turn_r"):
                    raise ValueError(f"'deg' is only supported on 'step turn_l' or 'step turn_r' in '{clause}'")
                val = _parse_dsl_float(v, k, positive=True)
                if not (15.0 <= val <= 180.0):
                    raise ValueError(f"step deg must be in [15, 180], got {val}")
                kv[k] = val
            elif k == "phase":
                if v not in _DSL_PHASES:
                    raise ValueError(f"Invalid phase='{v}' in '{clause}'")
                kv[k] = v
            elif k in ("spd", "hz", "amp", "r"):
                val = _parse_dsl_float(v, k, positive=True)
                if k == "spd" and not (10.0 <= val <= 100.0):
                    raise ValueError(f"spd must be in [10, 100], got {val}")
                kv[k] = val
            else:
                kv[k] = _parse_dsl_float(v, k, positive=False)

        if cmd == "lean" and not kv and not via:
            raise ValueError(f"'lean' requires at least one argument in '{clause}'")
        stmt["args"] = kv
        stmt["via"] = via
        parsed.append(stmt)

    return parsed


def _format_parsed_freestyle_dsl(stmts: list[dict]) -> str:
    lines: list[str] = []
    for s in stmts:
        cmd = s["cmd"]
        if cmd == "face":
            lines.append(f"face {s['expr']}")
        elif cmd == "hold":
            lines.append(f"hold {round(float(s['seconds']), 2):g}")
        else:
            parts = [str(cmd)]
            for pos_k in ("stance", "leg", "groove", "step_dir"):
                if pos_k in s:
                    parts.append(str(s[pos_k]))
            for k, v in (s.get("args") or {}).items():
                if isinstance(v, float):
                    parts.append(f"{k}={round(v, 1):g}")
                else:
                    parts.append(f"{k}={v}")
            if s.get("via"):
                parts.append("via")
            lines.append(" ".join(parts))
    return "\n".join(lines)


_PARSED_DSL_CACHE: dict[str, tuple[tuple[dict[str, object], ...], str]] = {}


def _parse_and_format_dsl_cached(dsl_text: str) -> tuple[tuple[dict[str, object], ...], str]:
    if isinstance(dsl_text, str) and len(dsl_text) <= 2048:
        hit = _PARSED_DSL_CACHE.get(dsl_text)
        if hit is not None:
            return hit
    stmts = tuple(parse_freestyle_dsl(dsl_text))
    canonical = _format_parsed_freestyle_dsl(list(stmts))
    if isinstance(dsl_text, str) and len(dsl_text) <= 2048:
        if len(_PARSED_DSL_CACHE) >= 1024:
            _PARSED_DSL_CACHE.clear()
        _PARSED_DSL_CACHE[dsl_text] = (stmts, canonical)
    return stmts, canonical


def validate_freestyle_dsl(dsl_text: str) -> str:
    """Validate `freestyle-dsl-v1` text and return canonical semicolon-free newline-normalized DSL."""
    return _parse_and_format_dsl_cached(dsl_text)[1]


def compile_freestyle_dsl(
    dsl_text: str,
    observation: dict,
    manifold: PoseManifold,
    *,
    live_body=None,
) -> dict[str, object]:
    """Compile `freestyle-dsl-v1` in < 2 ms into an executable, stance-preserving NeuralPose program."""
    stmts, canonical_dsl = _parse_and_format_dsl_cached(dsl_text)
    fb = _fast_numpy_body(manifold.body if live_body is None else live_body)

    live_deg = usable_joint_angles_deg(observation)
    initial_stance = classify_posture_stance(live_deg)
    active_stance = initial_stance
    mean_live_sh = 0.25 * (live_deg[0] + live_deg[3] + live_deg[6] + live_deg[9]) if len(live_deg) == 12 else 0.0
    prone_anchor: tuple[float, ...] = LAY_DOWN_ANGLES_DEG if mean_live_sh < -14.0 else REST_ANGLES_DEG
    active_lean = {
        "dx": 0.0,
        "dy": 0.0,
        "dz": 0.0,
        "yaw": 0.0,
        "pitch": 0.0,
        "roll": 0.0,
        "wid": 0.0,
    }
    crouch_base_dz = 0.0
    crouch_base_wid = 0.0

    stance_anchors: dict[str, tuple[float, ...]] = {
        "stand": STAND_ANGLES_DEG,
        "sit": SIT_ANGLES_DEG,
        "crouch": CROUCH_ANGLES_DEG,
        "rest": REST_ANGLES_DEG,
        "lay_down": LAY_DOWN_ANGLES_DEG,
    }

    def _is_gentle_prone_lean(kv_d: dict[str, object]) -> bool:
        return (
            abs(float(kv_d.get("dx", 0.0))) <= 12.0
            and abs(float(kv_d.get("dy", 0.0))) <= 12.0
            and -8.0 <= float(kv_d.get("dz", 0.0)) <= 10.0
            and abs(float(kv_d.get("yaw", 0.0))) <= 12.0
            and abs(float(kv_d.get("pitch", 0.0))) <= 12.0
            and abs(float(kv_d.get("roll", 0.0))) <= 10.0
            and abs(float(kv_d.get("wid", 0.0))) <= 10.0
        )

    def _paw_xyz_limits(st: str, leg_idxs: list[int]) -> tuple[float, float, float]:
        is_front = all(li >= 2 for li in leg_idxs)
        if not is_front:
            return 62.0, 38.0, 65.0
        if st == "sit":
            return 82.0, 42.0, 90.0
        if st == "stand":
            return 82.0, 42.0, 85.0
        return 76.0, 40.0, 65.0

    def _spd_hz_scale(spd_val: float) -> float:
        return max(0.42, min(1.25, float(spd_val) / 70.0))

    def _ensure_grounded_stance(*, need_standing_macro: bool = False) -> tuple[str, tuple[float, ...]]:
        nonlocal active_stance
        if active_stance == "prone":
            active_stance = "stand" if need_standing_macro else "crouch"
        if active_stance == "sit":
            return "sit", SIT_ANGLES_DEG
        if active_stance == "crouch":
            return "crouch", CROUCH_ANGLES_DEG
        return "stand", STAND_ANGLES_DEG

    def _clamp_lean(st: str, d: dict[str, float]) -> dict[str, float]:
        if st == "prone":
            return {
                "dx": max(-12.0, min(12.0, d["dx"])),
                "dy": max(-12.0, min(12.0, d["dy"])),
                "dz": max(-8.0, min(10.0, d["dz"])),
                "yaw": max(-12.0, min(12.0, d["yaw"])),
                "pitch": max(-12.0, min(12.0, d["pitch"])),
                "roll": max(-10.0, min(10.0, d["roll"])),
                "wid": max(-8.0, min(10.0, d["wid"])),
            }
        if st == "sit":
            return {
                "dx": max(-26.0, min(24.0, d["dx"])),
                "dy": max(-20.0, min(20.0, d["dy"])),
                "dz": max(-14.0, min(12.0, d["dz"])),
                "yaw": max(-18.0, min(18.0, d["yaw"])),
                "pitch": max(-20.0, min(14.0, d["pitch"])),
                "roll": max(-12.0, min(12.0, d["roll"])),
                "wid": max(-10.0, min(16.0, d["wid"])),
            }
        if st == "crouch":
            # CROUCH_ANGLES_DEG is already -22 mm below STAND_ANGLES_DEG (crank = -36 deg);
            # clamping dz >= -7.0 mm keeps crouch maneuvers inside crouched stance without belly-crawling into `prone`.
            return {
                "dx": max(-28.0, min(28.0, d["dx"])),
                "dy": max(-24.0, min(24.0, d["dy"])),
                "dz": max(-7.0, min(16.0, d["dz"])),
                "yaw": max(-22.0, min(22.0, d["yaw"])),
                "pitch": max(-14.0, min(14.0, d["pitch"])),
                "roll": max(-14.0, min(14.0, d["roll"])),
                "wid": max(-12.0, min(18.0, d["wid"])),
            }
        return {
            "dx": max(-30.0, min(30.0, d["dx"])),
            "dy": max(-26.0, min(26.0, d["dy"])),
            "dz": max(-34.0, min(14.0, d["dz"])),
            "yaw": max(-22.0, min(22.0, d["yaw"])),
            "pitch": max(-20.0, min(20.0, d["pitch"])),
            "roll": max(-16.0, min(16.0, d["roll"])),
            "wid": max(-12.0, min(18.0, d["wid"])),
        }

    lean_cache = getattr(fb, "_lean_deg_cache", None)
    if lean_cache is None:
        lean_cache = {}
        setattr(fb, "_lean_deg_cache", lean_cache)

    def _lean_key(anchor: tuple[float, ...], cl: dict[str, float]) -> tuple:
        return (
            id(anchor),
            round(cl["dx"], 2),
            round(cl["dy"], 2),
            round(cl["dz"], 2),
            round(cl["yaw"], 2),
            round(cl["pitch"], 2),
            round(cl["roll"], 2),
            round(cl["wid"], 2),
        )

    paw_precomputed: dict[int, tuple[list[float], list[float]]] = {}

    def _prewarm_lean_batch() -> None:
        """Vectorize all uncached `(anchor, cl)` and single-pose `paw` solves into 1 batch pass (< 1.2 ms)."""
        sim_stance = initial_stance
        sim_prone_anc = prone_anchor
        sim_lean = {k: 0.0 for k in active_lean}
        sim_cdz, sim_cwid = 0.0, 0.0
        pending_by_anchor: dict[int, tuple[tuple[float, ...], list[tuple], list[dict[str, float]]]] = {}
        pending_paws: list[tuple[int, tuple[float, ...], dict[str, float], list[int], float, float, float]] = []

        def _enqueue(anc: tuple[float, ...], cl_d: dict[str, float]) -> None:
            k = _lean_key(anc, cl_d)
            if k in lean_cache or all(abs(v) <= 1e-6 for v in k[1:]):
                return
            bucket = pending_by_anchor.get(id(anc))
            if bucket is None:
                pending_by_anchor[id(anc)] = (anc, [k], [cl_d])
            elif k not in bucket[1]:
                bucket[1].append(k)
                bucket[2].append(cl_d)

        for s_idx, s in enumerate(stmts):
            c = str(s["cmd"])
            if c in ("face", "hold"):
                continue
            kv_s = dict(s.get("args") or {})
            if c == "stance":
                st_t = str(s["stance"])
                if st_t in ("lay_down", "rest"):
                    sim_stance = "prone"
                    sim_prone_anc = LAY_DOWN_ANGLES_DEG if st_t == "lay_down" else REST_ANGLES_DEG
                else:
                    sim_stance = st_t
                sim_lean = {k: 0.0 for k in sim_lean}
                sim_cdz, sim_cwid = 0.0, 0.0
                continue
            if c == "step":
                sim_stance = "stand"
                sim_lean = {k: 0.0 for k in sim_lean}
                sim_cdz, sim_cwid = 0.0, 0.0
                continue
            if c == "crouch":
                sim_stance = "crouch"
                sim_cdz = float(kv_s.get("dz", 0.0))
                sim_cwid = float(kv_s.get("wid", 0.0))
                sim_lean = _clamp_lean(
                    "crouch",
                    {
                        "dx": float(kv_s.get("dx", 0.0)),
                        "dy": float(kv_s.get("dy", 0.0)),
                        "dz": sim_cdz,
                        "yaw": float(kv_s.get("yaw", 0.0)),
                        "pitch": float(kv_s.get("pitch", 0.0)),
                        "roll": float(kv_s.get("roll", 0.0)),
                        "wid": sim_cwid,
                    },
                )
                _enqueue(CROUCH_ANGLES_DEG, sim_lean)
                continue
            if sim_stance == "prone":
                keep_prone = (c == "lean" and _is_gentle_prone_lean(kv_s)) or (
                    c == "groove"
                    and str(s.get("groove")) in _DSL_PRONE_GROOVES
                    and float(kv_s.get("amp", 8.0)) <= 12.0
                )
                if not keep_prone:
                    sim_stance = "stand" if (c in _DSL_MACROS) else "crouch"
            anc_s = (
                sim_prone_anc
                if sim_stance == "prone"
                else (SIT_ANGLES_DEG if sim_stance == "sit" else (CROUCH_ANGLES_DEG if sim_stance == "crouch" else STAND_ANGLES_DEG))
            )
            if c == "lean":
                def_dz = sim_cdz if sim_stance == "crouch" else 0.0
                def_wid = sim_cwid if sim_stance == "crouch" else 0.0
                sim_lean = _clamp_lean(
                    sim_stance,
                    {
                        "dx": float(kv_s.get("dx", 0.0)),
                        "dy": float(kv_s.get("dy", 0.0)),
                        "dz": float(kv_s.get("dz", def_dz)),
                        "yaw": float(kv_s.get("yaw", 0.0)),
                        "pitch": float(kv_s.get("pitch", 0.0)),
                        "roll": float(kv_s.get("roll", 0.0)),
                        "wid": float(kv_s.get("wid", def_wid)),
                    },
                )
                _enqueue(anc_s, sim_lean)
            elif c == "paw":
                cl_p = _clamp_lean(
                    sim_stance,
                    {
                        **sim_lean,
                        "pitch": float(kv_s.get("pitch", sim_lean["pitch"])),
                        "yaw": float(kv_s.get("yaw", sim_lean["yaw"])),
                        "roll": float(kv_s.get("roll", sim_lean["roll"])),
                        "dz": float(kv_s.get("dz", sim_lean["dz"])),
                    },
                )
                if any(k in kv_s for k in ("pitch", "yaw", "roll", "dz")):
                    sim_lean = dict(cl_p)
                has_o = ("n" in kv_s) or any(abs(float(kv_s.get(ax, 0.0))) > 1e-6 for ax in ("ox", "oy", "oz"))
                if has_o:
                    _enqueue(anc_s, cl_p)
                else:
                    l_idx = _legs_from_dsl_token(str(s["leg"]))
                    if len(l_idx) == 1:
                        li = l_idx[0]
                        dx_b = (-8.0 if li >= 2 else 8.0) if sim_stance != "sit" else -2.0
                        dy_b = -8.5 if li in (0, 2) else 8.5
                    else:
                        dx_b = -10.0 if sim_stance != "sit" else -3.0
                        dy_b = 0.0
                    braced = _clamp_lean(sim_stance, {**cl_p, "dx": cl_p["dx"] + dx_b, "dy": cl_p["dy"] + dy_b})
                    _enqueue(anc_s, braced)
                    x_hi, y_hi, z_hi = _paw_xyz_limits(sim_stance, l_idx)
                    px = max(-42.0, min(x_hi, float(kv_s.get("x", 24.0))))
                    py = max(-y_hi, min(y_hi, float(kv_s.get("y", 0.0))))
                    pz = max(0.0, min(z_hi, float(kv_s.get("z", 28.0))))
                    pending_paws.append((s_idx, anc_s, braced, l_idx, px, py, pz))
            elif c == "shrug":
                leg_sh = str(s.get("leg") or "front")
                amp_sh = max(3.0, min(26.0, float(kv_s.get("amp", 12.0))))
                sc_sh = amp_sh / 12.0
                roll_sh = 4.5 * min(1.4, sc_sh) if leg_sh == "fl" else (-4.5 * min(1.4, sc_sh) if leg_sh == "fr" else 0.0)
                _enqueue(anc_s, sim_lean)
                _enqueue(
                    anc_s,
                    _clamp_lean(
                        sim_stance,
                        {
                            **sim_lean,
                            "dz": sim_lean["dz"] + 7.5 * min(1.35, sc_sh),
                            "pitch": sim_lean["pitch"] + 3.0 * min(1.35, sc_sh),
                            "roll": sim_lean["roll"] + roll_sh,
                        },
                    ),
                )
            elif c == "knead":
                _enqueue(anc_s, _clamp_lean(sim_stance, {**sim_lean, "dz": float(kv_s.get("dz", sim_lean["dz"])), "pitch": float(kv_s.get("pitch", sim_lean["pitch"]))}))
            elif c == "stir":
                _enqueue(anc_s, _clamp_lean(sim_stance, {**sim_lean, "pitch": float(kv_s.get("pitch", sim_lean["pitch"])), "yaw": float(kv_s.get("yaw", sim_lean["yaw"]))}))
            elif c == "arch":
                amp_a = max(4.0, min(32.0, float(kv_s.get("amp", 18.0))))
                sc_a = amp_a / 18.0
                _enqueue(anc_s, sim_lean)
                _enqueue(anc_s, _clamp_lean(sim_stance, {**sim_lean, "dz": sim_lean["dz"] + 11.0 * min(1.25, sc_a), "pitch": sim_lean["pitch"] - 9.0 * min(1.3, sc_a), "wid": sim_lean["wid"] - 3.5}))
            else:
                _enqueue(anc_s, sim_lean)

        for _, (anc_t, keys_b, cls_b) in pending_by_anchor.items():
            is_prone_anc = anc_t is REST_ANGLES_DEG or anc_t is LAY_DOWN_ANGLES_DEG
            transforms_b = [((d["dx"], d["dy"], d["dz"]), (d["roll"], -d["pitch"], d["yaw"])) for d in cls_b]
            wids_b = [d["wid"] for d in cls_b]
            solved_b = _resolve_spatial_deg_batch_fast(
                manifold,
                anc_t,
                transforms_b,
                stance_width_deg=wids_b,
                couple_dx=not is_prone_anc,
                live_body=live_body,
            )
            for k_item, deg_item in zip(keys_b, solved_b):
                if len(lean_cache) < 4096:
                    lean_cache[k_item] = tuple(deg_item)

        if pending_paws:
            p_cnt = len(pending_paws)
            sup_degs: list[list[float]] = []
            for _, anc_p, braced_p, *_ in pending_paws:
                k_p = _lean_key(anc_p, braced_p)
                hit_p = lean_cache.get(k_p)
                sup_degs.append(list(hit_p) if hit_p is not None else _project_angles_fast(manifold, anc_p, live_body=live_body))
            q_sups = np.deg2rad(np.asarray(sup_degs, dtype=np.float64).reshape(p_cnt, 4, 3))
            feet_sups, _ = fb.forward(q_sups)
            des_paws = feet_sups.copy()
            sup_masks: list[list[float]] = []
            for p_i, (_, anc_p, _, l_idx, px, py, pz) in enumerate(pending_paws):
                sm = [1.0, 1.0, 1.0, 1.0]
                # Low paw targets (<=25 mm) stay floor-referenced (`feet_sups`); elevated gesture/brow/salute
                # targets (>=50 mm) blend smoothly to torso-anchor reference so snout/brow gestures track the head!
                if pz > 25.0:
                    _, feet_anc = _anchor_state_fast(fb, anc_p)
                    alpha_t = min(1.0, (pz - 25.0) / 25.0)
                else:
                    feet_anc = None
                    alpha_t = 0.0
                for li in l_idx:
                    ym = -1.0 if (len(l_idx) > 1 and li in (1, 3)) else 1.0
                    if feet_anc is not None and alpha_t > 0.0:
                        base_pt = (1.0 - alpha_t) * feet_sups[p_i, li] + alpha_t * feet_anc[li]
                    else:
                        base_pt = feet_sups[p_i, li]
                    des_paws[p_i, li] = base_pt + np.array((px, ym * py, pz), dtype=np.float64)
                    sm[li] = 0.0
                sup_masks.append(sm)
            q_p_rad = _decode_local_feet_batch_fast(fb, des_paws, q_sups[0], elevated_front_arc=True)
            q_p_deg = np.rad2deg(q_p_rad.reshape(p_cnt, 12))
            for p_i, (s_idx, _, _, l_idx, *_) in enumerate(pending_paws):
                out_deg = list(sup_degs[p_i])
                row_deg = q_p_deg[p_i].tolist()
                for li in l_idx:
                    out_deg[li * 3 : li * 3 + 3] = row_deg[li * 3 : li * 3 + 3]
                paw_precomputed[s_idx] = (out_deg, sup_masks[p_i])

    _prewarm_lean_batch()

    def _resolve_lean_deg(anchor: tuple[float, ...], cl: dict[str, float]) -> list[float]:
        key = _lean_key(anchor, cl)
        hit = lean_cache.get(key)
        if hit is not None:
            return list(hit)
        if all(abs(v) <= 1e-6 for v in key[1:]):
            res = _project_angles_fast(manifold, anchor, live_body=live_body)
        else:
            is_prone_anc = anchor is REST_ANGLES_DEG or anchor is LAY_DOWN_ANGLES_DEG
            res = _resolve_spatial_deg_fast(
                manifold,
                anchor,
                translation_mm=(cl["dx"], cl["dy"], cl["dz"]),
                rotation_deg=(cl["roll"], -cl["pitch"], cl["yaw"]),
                stance_width_deg=cl["wid"],
                couple_dx=not is_prone_anc,
                live_body=live_body,
            )
        if len(lean_cache) < 4096:
            lean_cache[key] = tuple(res)
        return res

    program: list[dict] = []
    for stmt_idx, s in enumerate(stmts):
        cmd = str(s["cmd"])
        if cmd == "face":
            program.append(_face_op(str(s["expr"])))
            continue
        if cmd == "hold":
            program.append(_hold_op(float(s["seconds"])))
            continue

        kv: dict[str, object] = dict(s.get("args") or {})
        spd = float(kv.get("spd", 70.0))
        via = bool(s.get("via", False))

        if cmd == "stance":
            st_target = str(s["stance"])
            active_lean = {k: 0.0 for k in active_lean}
            crouch_base_dz = 0.0
            crouch_base_wid = 0.0
            if st_target == "stand" and not via and spd == 70.0:
                program.append({"name": "stand", "arguments": {}})
                active_stance = "stand"
                continue
            if st_target == "lay_down" and active_stance in ("stand", "sit"):
                crouch_deg = _project_angles_fast(manifold, CROUCH_ANGLES_DEG, live_body=live_body)
                program.append(_pose_op(crouch_deg, min(70.0, spd), via=True))
            goal_deg = _project_angles_fast(manifold, stance_anchors[st_target], live_body=live_body)
            program.append(_pose_op(goal_deg, spd, taper_deg=0.0, via=via))
            if st_target in ("lay_down", "rest"):
                active_stance = "prone"
                prone_anchor = LAY_DOWN_ANGLES_DEG if st_target == "lay_down" else REST_ANGLES_DEG
            else:
                active_stance = st_target
            continue

        if cmd == "step":
            step_dir = str(s["step_dir"])
            gait_cmd = _DSL_STEP_TO_GAIT[step_dir]
            deg_opt = float(kv["deg"]) if "deg" in kv else None
            if "n" in kv:
                cycles = int(kv["n"])
            elif deg_opt is not None:
                cycles = max(1, min(6, int(round(deg_opt / 25.0))))
            else:
                cycles = 2
            if active_stance != "stand" or any(abs(v) > 1e-6 for v in active_lean.values()):
                if spd == 70.0:
                    program.append({"name": "stand", "arguments": {}})
                else:
                    stand_deg = _project_angles_fast(manifold, STAND_ANGLES_DEG, live_body=live_body)
                    program.append(_pose_op(stand_deg, max(60.0, spd), taper_deg=0.0))
            active_stance = "stand"
            active_lean = {k: 0.0 for k in active_lean}
            crouch_base_dz = 0.0
            crouch_base_wid = 0.0
            gait_op: dict[str, object] = {
                "name": "gait",
                "arguments": {
                    "command": gait_cmd,
                    "speed_pct": round(spd, 1),
                    "cycles": cycles,
                },
            }
            if deg_opt is not None:
                gait_op["turn_deg"] = round(deg_opt, 1)
            program.append(gait_op)
            continue

        if cmd == "crouch":
            active_stance = "crouch"
            crouch_base_dz = float(kv.get("dz", 0.0))
            crouch_base_wid = float(kv.get("wid", 0.0))
            active_lean = _clamp_lean(
                "crouch",
                {
                    "dx": float(kv.get("dx", 0.0)),
                    "dy": float(kv.get("dy", 0.0)),
                    "dz": crouch_base_dz,
                    "yaw": float(kv.get("yaw", 0.0)),
                    "pitch": float(kv.get("pitch", 0.0)),
                    "roll": float(kv.get("roll", 0.0)),
                    "wid": crouch_base_wid,
                },
            )
            goal_deg = _resolve_lean_deg(CROUCH_ANGLES_DEG, active_lean)
            program.append(_pose_op(goal_deg, spd, taper_deg=0.0, via=via))
            continue

        if cmd == "lean":
            if active_stance == "prone" and _is_gentle_prone_lean(kv):
                st_name, anchor = "prone", prone_anchor
            else:
                st_name, anchor = _ensure_grounded_stance()
            default_dz = crouch_base_dz if st_name == "crouch" else 0.0
            default_wid = crouch_base_wid if st_name == "crouch" else 0.0
            active_lean = _clamp_lean(
                st_name,
                {
                    "dx": float(kv.get("dx", 0.0)),
                    "dy": float(kv.get("dy", 0.0)),
                    "dz": float(kv.get("dz", default_dz)),
                    "yaw": float(kv.get("yaw", 0.0)),
                    "pitch": float(kv.get("pitch", 0.0)),
                    "roll": float(kv.get("roll", 0.0)),
                    "wid": float(kv.get("wid", default_wid)),
                },
            )
            goal_deg = _resolve_lean_deg(anchor, active_lean)
            program.append(_pose_op(goal_deg, spd, taper_deg=0.0, via=via))
            continue

        if cmd == "shrug":
            st_name, anchor = _ensure_grounded_stance()
            leg_sh = str(s.get("leg") or "front")
            amp_sh = max(3.0, min(26.0, float(kv.get("amp", 12.0))))
            n_sh = int(kv.get("n", 1))
            sc_sh = amp_sh / 12.0
            roll_sh = 4.5 * min(1.4, sc_sh) if leg_sh == "fl" else (-4.5 * min(1.4, sc_sh) if leg_sh == "fr" else 0.0)
            cl_base = _clamp_lean(st_name, active_lean)
            cl_up = _clamp_lean(
                st_name,
                {
                    **cl_base,
                    "dz": cl_base["dz"] + 7.5 * min(1.35, sc_sh),
                    "pitch": cl_base["pitch"] + 3.0 * min(1.35, sc_sh),
                    "roll": cl_base["roll"] + roll_sh,
                },
            )
            settled_deg = _resolve_lean_deg(anchor, cl_base)
            shrug_deg = list(_resolve_lean_deg(anchor, cl_up))
            flare_deg = min(20.0, max(4.0, amp_sh))
            sh_targets = ((2, 6),) if leg_sh == "fl" else (((3, 9),) if leg_sh == "fr" else ((2, 6), (3, 9)))
            for leg_i, sh_idx in sh_targets:
                lo_deg = PoseManifold.SHOULDER_MECHANICAL_LIMITS_DEG[leg_i][0]
                shrug_deg[sh_idx] = round(max(lo_deg, shrug_deg[sh_idx] - flare_deg), 3)
            if n_sh <= 1:
                program.append(_pose_op(shrug_deg, spd, taper_deg=0.0, via=via))
                if not via:
                    hold_sh = max(0.22, min(0.55, 0.32 * (70.0 / max(25.0, spd))))
                    program.append(_hold_op(hold_sh))
                    program.append(_pose_op(settled_deg, spd, taper_deg=0.0))
            else:
                spec = {
                    "kind": "shrug",
                    "stance": st_name,
                    "base_deg": list(anchor),
                    "settled_deg": settled_deg,
                    "shrug_deg": shrug_deg,
                    "n": n_sh,
                    "hz": round(1.6 * _spd_hz_scale(spd), 2),
                    "via": via,
                }
                program.append(_pose_op(shrug_deg if via else settled_deg, spd, taper_deg=0.0, via=via, curve_spec=spec))
            continue

        if cmd == "knead":
            st_name, anchor = _ensure_grounded_stance()
            dz_k = float(kv.get("dz", active_lean["dz"]))
            pitch_k = float(kv.get("pitch", active_lean["pitch"]))
            cl = _clamp_lean(st_name, {**active_lean, "dz": dz_k, "pitch": pitch_k})
            settled_deg = _resolve_lean_deg(anchor, cl)
            hz_k = float(kv["hz"]) if "hz" in kv else round(1.5 * _spd_hz_scale(spd), 2)
            spec = {
                "kind": "knead",
                "stance": st_name,
                "base_deg": list(anchor),
                "amp": float(kv.get("amp", 16.0)),
                "n": int(kv.get("n", 3)),
                "hz": hz_k,
                "dx": cl["dx"],
                "dy": cl["dy"],
                "dz": cl["dz"],
                "yaw": cl["yaw"],
                "pitch": cl["pitch"],
                "roll": cl["roll"],
                "wid": cl["wid"],
            }
            program.append(_pose_op(settled_deg, spd, taper_deg=0.0, curve_spec=spec))
            continue

        if cmd == "stir":
            st_name, anchor = _ensure_grounded_stance()
            leg_tok = str(s["leg"])
            leg_indices = _legs_from_dsl_token(leg_tok)
            z_stir_max = 78.0 if st_name in ("stand", "sit") else 65.0
            r = max(3.0, min(24.0, float(kv.get("r", 10.0))))
            cx_o = max(-35.0, min(80.0, float(kv.get("x", 26.0))))
            cy_o = max(-38.0, min(38.0, float(kv.get("y", -6.0 if leg_tok == "fr" else (6.0 if leg_tok == "fl" else 0.0)))))
            cz_o = max(6.0, min(z_stir_max, float(kv.get("z", 34.0))))
            cl = _clamp_lean(
                st_name,
                {
                    **active_lean,
                    "pitch": float(kv.get("pitch", active_lean["pitch"])),
                    "yaw": float(kv.get("yaw", active_lean["yaw"])),
                },
            )
            settled_deg = _resolve_lean_deg(anchor, cl)
            hz_st = float(kv["hz"]) if "hz" in kv else round(1.5 * _spd_hz_scale(spd), 2)
            spec = {
                "kind": "paw_osc",
                "stance": st_name,
                "base_deg": list(anchor),
                "leg_indices": leg_indices,
                "center_mm": [cx_o, cy_o, cz_o],
                "osc_mm": [r, r, round(0.35 * r, 2)],
                "phase": str(kv.get("phase", "circle")),
                "n": int(kv.get("n", 3)),
                "hz": hz_st,
                "dx": cl["dx"],
                "dy": cl["dy"],
                "dz": cl["dz"],
                "yaw": cl["yaw"],
                "pitch": cl["pitch"],
                "roll": cl["roll"],
                "wid": cl["wid"],
                "via": False,
            }
            program.append(_pose_op(settled_deg, spd, taper_deg=0.0, curve_spec=spec))
            continue

        if cmd == "paw":
            st_name, anchor = _ensure_grounded_stance()
            leg_tok = str(s["leg"])
            leg_indices = _legs_from_dsl_token(leg_tok)
            x_hi, y_hi, z_hi = _paw_xyz_limits(st_name, leg_indices)
            x_o = max(-42.0, min(x_hi, float(kv.get("x", 24.0))))
            y_o = max(-y_hi, min(y_hi, float(kv.get("y", 0.0))))
            z_o = max(0.0, min(z_hi, float(kv.get("z", 28.0))))
            ox = float(kv.get("ox", 0.0))
            oy = float(kv.get("oy", 0.0))
            oz = float(kv.get("oz", 0.0))
            has_osc = ("n" in kv) or any(abs(v) > 1e-6 for v in (ox, oy, oz))
            cl = _clamp_lean(
                st_name,
                {
                    **active_lean,
                    "pitch": float(kv.get("pitch", active_lean["pitch"])),
                    "yaw": float(kv.get("yaw", active_lean["yaw"])),
                    "roll": float(kv.get("roll", active_lean["roll"])),
                    "dz": float(kv.get("dz", active_lean["dz"])),
                },
            )
            if any(k in kv for k in ("pitch", "yaw", "roll", "dz")):
                active_lean = dict(cl)

            if has_osc:
                if abs(ox) <= 1e-6 and abs(oy) <= 1e-6 and abs(oz) <= 1e-6:
                    ox, oy, oz = 8.0, 8.0, 4.0
                settled_deg = _resolve_lean_deg(anchor, cl)
                hz_p = float(kv["hz"]) if "hz" in kv else round(1.5 * _spd_hz_scale(spd), 2)
                spec = {
                    "kind": "paw_osc",
                    "stance": st_name,
                    "base_deg": list(anchor),
                    "leg_indices": leg_indices,
                    "center_mm": [x_o, y_o, z_o],
                    "osc_mm": [ox, oy, oz],
                    "phase": str(kv.get("phase", "sync" if len(leg_indices) == 1 else "alt")),
                    "n": int(kv.get("n", 2)),
                    "hz": hz_p,
                    "dx": cl["dx"],
                    "dy": cl["dy"],
                    "dz": cl["dz"],
                    "yaw": cl["yaw"],
                    "pitch": cl["pitch"],
                    "roll": cl["roll"],
                    "wid": cl["wid"],
                    "via": via,
                }
                program.append(_pose_op(settled_deg, spd, taper_deg=0.0, via=via, curve_spec=spec))
            else:
                paw_deg, sup_mask = paw_precomputed[stmt_idx]
                program.append(_pose_op(paw_deg, spd, taper_deg=0.0, via=via, leg_support=sup_mask))
            continue

        if cmd in _DSL_LIMB_VERBS:
            st_name, anchor = _ensure_grounded_stance()
            leg_indices = _legs_from_dsl_token(str(s["leg"]))
            cl = _clamp_lean(st_name, active_lean)
            settled_deg = _resolve_lean_deg(anchor, cl)
            base_hz = 2.2 if cmd == "tap" else 1.7
            hz_lv = float(kv["hz"]) if "hz" in kv else round(base_hz * _spd_hz_scale(spd), 2)
            default_amp = 22.0 if cmd == "stomp" else (18.0 if cmd == "tap" else 20.0)
            spec = {
                "kind": "limb_cycle",
                "verb": cmd,
                "stance": st_name,
                "base_deg": list(anchor),
                "leg_indices": leg_indices,
                "n": int(kv.get("n", 2)),
                "hz": hz_lv,
                "amp": float(kv.get("amp", default_amp)),
                "dx": cl["dx"],
                "dy": cl["dy"],
                "dz": cl["dz"],
                "yaw": cl["yaw"],
                "pitch": cl["pitch"],
                "roll": cl["roll"],
                "wid": cl["wid"],
                **({k: float(kv[k]) for k in ("x", "y", "z") if k in kv}),
            }
            program.append(_pose_op(settled_deg, spd, taper_deg=0.0, curve_spec=spec))
            continue

        if cmd == "groove":
            g_name = str(s["groove"])
            if active_stance == "prone" and g_name in _DSL_PRONE_GROOVES and float(kv.get("amp", 8.0)) <= 12.0:
                st_name, anchor = "prone", prone_anchor
            else:
                st_name, anchor = _ensure_grounded_stance()
            cl = _clamp_lean(st_name, active_lean)
            settled_deg = _resolve_lean_deg(anchor, cl)
            g_extra: dict[str, object] = {k: kv[k] for k in ("amp", "n", "hz") if k in kv}
            if "hz" not in g_extra and spd != 70.0:
                default_hz_map = {
                    "wag": 2.2,
                    "wiggle": 2.0,
                    "bounce": 1.8,
                    "sway": 1.1,
                    "shiver": 3.4,
                    "breathe": 0.65,
                    "nod": 1.6,
                    "headshake": 1.8,
                }
                g_extra["hz"] = round(default_hz_map.get(g_name, 1.8) * _spd_hz_scale(spd), 2)
            spec = {
                "kind": "groove",
                "groove": g_name,
                "stance": st_name,
                "base_deg": list(anchor),
                "dx": cl["dx"],
                "dy": cl["dy"],
                "dz": cl["dz"],
                "yaw": cl["yaw"],
                "pitch": cl["pitch"],
                "roll": cl["roll"],
                "wid": cl["wid"],
                **g_extra,
            }
            program.append(_pose_op(settled_deg, spd, taper_deg=0.0, curve_spec=spec))
            continue

        if cmd in _DSL_MACROS:
            st_name, anchor = _ensure_grounded_stance(need_standing_macro=(active_stance == "prone"))
            amp = max(4.0, min(32.0, float(kv.get("amp", 18.0))))
            scale = amp / 18.0
            cl = _clamp_lean(st_name, active_lean)
            settled_deg = _resolve_lean_deg(anchor, cl)
            if cmd == "bow":
                if st_name == "sit":
                    bow_cl = _clamp_lean("sit", {**cl, "pitch": cl["pitch"] - 10.5 * scale, "dz": cl["dz"] - 5.5 * scale})
                    bow_deg = _resolve_lean_deg(SIT_ANGLES_DEG, bow_cl)
                else:
                    bow_raw = [
                        0.0,
                        min(24.0, 12.0 * scale),
                        max(-86.0, -62.0 - 7.0 * scale),
                        0.0,
                        min(24.0, 12.0 * scale),
                        max(-86.0, -62.0 - 7.0 * scale),
                        0.0,
                        -21.5,
                        min(-18.0, -36.0 + 9.0 * scale),
                        0.0,
                        -21.5,
                        min(-18.0, -36.0 + 9.0 * scale),
                    ]
                    bow_deg = _resolve_spatial_deg_fast(
                        manifold,
                        bow_raw,
                        rotation_deg=(cl["roll"], 0.0, cl["yaw"]),
                        stance_width_deg=cl["wid"],
                        live_body=live_body,
                    )
                program.append(_pose_op(bow_deg, spd, taper_deg=0.0, via=via))
                if not via:
                    program.append(_hold_op(0.45))
                    program.append(_pose_op(settled_deg, spd, taper_deg=0.0))
            elif cmd == "stretch":
                if st_name == "sit":
                    s_raw = list(SIT_ANGLES_DEG)
                    s_raw[6:12] = [
                        -14.0,
                        min(52.0, 36.0 + 8.0 * scale),
                        min(28.0, 14.0 + 6.0 * scale),
                        -14.0,
                        min(52.0, 36.0 + 8.0 * scale),
                        min(28.0, 14.0 + 6.0 * scale),
                    ]
                    stretch_deg = _project_angles_fast(manifold, s_raw, live_body=live_body)
                else:
                    s_raw = [
                        0.0,
                        -18.0,
                        -42.0,
                        0.0,
                        -18.0,
                        -42.0,
                        0.0,
                        min(54.0, 38.0 + 10.0 * scale),
                        min(38.0, 22.0 + 10.0 * scale),
                        0.0,
                        min(54.0, 38.0 + 10.0 * scale),
                        min(38.0, 22.0 + 10.0 * scale),
                    ]
                    stretch_deg = _project_angles_fast(manifold, s_raw, live_body=live_body)
                program.append(_pose_op(stretch_deg, max(45.0, spd - 5.0), taper_deg=0.0, via=via))
                if not via:
                    program.append(_hold_op(0.55))
                    program.append(_pose_op(settled_deg, spd, taper_deg=0.0))
            else:  # arch
                arch_cl = _clamp_lean(
                    st_name,
                    {
                        **cl,
                        "dz": cl["dz"] + 11.0 * min(1.25, scale),
                        "pitch": cl["pitch"] - 9.0 * min(1.3, scale),
                        "wid": cl["wid"] - 3.5,
                    },
                )
                arch_deg = _resolve_lean_deg(anchor, arch_cl)
                program.append(_pose_op(arch_deg, spd, taper_deg=0.0, via=via))
                if not via:
                    program.append(_hold_op(0.35))
                    program.append(_pose_op(settled_deg, spd, taper_deg=0.0))
            continue

    return {
        "program": program,
        "dsl": canonical_dsl,
        "stance": initial_stance,
        "target_stance": active_stance,
    }
