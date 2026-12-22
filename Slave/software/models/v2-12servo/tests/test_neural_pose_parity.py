"""Closed-loop trajectory parity gate between C ainekio_v2_neural_pose_step and Python QuantSimActor."""
from __future__ import annotations

import math
from pathlib import Path
import subprocess
import sys

try:
    import numpy as np
    import torch
except ModuleNotFoundError:
    sys.exit(77)

ROOT = Path(__file__).resolve().parents[5]
for p in (ROOT, ROOT / "experiments/freestyle", ROOT / "Master", ROOT / "Slave/software"):
    s = str(p)
    if s not in sys.path:
        sys.path.insert(0, s)

try:
    from experiments.freestyle.neural_pose.contract import PoseObservationHistory, assemble_pose_features
    from experiments.freestyle.neural_pose.goals import PoseManifold, SIT_ANGLES_DEG, STAND_ANGLES_DEG
except Exception:
    sys.exit(77)


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: test_neural_pose_parity.py <path/to/test_v2_neural_pose>", file=sys.stderr)
        return 2
    cli_bin = Path(sys.argv[1]).resolve()
    bin_path = Path(__file__).resolve().parents[1] / "motions/neural_pose/policy.bin"
    bin_bytes = bin_path.read_bytes()

    pos = 0
    obs_len = 1290
    obs_mean = np.frombuffer(bin_bytes, dtype="<f4", count=obs_len, offset=pos).copy()
    pos += obs_len * 4
    obs_std = np.frombuffer(bin_bytes, dtype="<f4", count=obs_len, offset=pos).copy()
    pos += obs_len * 4
    obs_perm = np.frombuffer(bin_bytes, dtype="<u2", count=obs_len, offset=pos).astype(np.int64)
    pos += obs_len * 2
    obs_sign = np.frombuffer(bin_bytes, dtype="<i1", count=obs_len, offset=pos).astype(np.float32)
    pos += obs_len
    act_perm = np.frombuffer(bin_bytes, dtype="<u1", count=12, offset=pos).astype(np.int64)
    pos += 12
    act_sign = np.frombuffer(bin_bytes, dtype="<i1", count=12, offset=pos).astype(np.float32)
    pos += 12

    layers = []
    for rows, cols in ((512, 1290), (256, 512), (128, 256), (12, 128)):
        ws = np.frombuffer(bin_bytes, dtype="<f4", count=rows, offset=pos).copy()
        pos += rows * 4
        b = np.frombuffer(bin_bytes, dtype="<f4", count=rows, offset=pos).copy()
        pos += rows * 4
        wq = np.frombuffer(bin_bytes, dtype="<i1", count=rows * cols, offset=pos).reshape(rows, cols).copy()
        pos += rows * cols
        layers.append((wq, ws, b))
    assert pos == len(bin_bytes)

    def quant_vec(v: np.ndarray) -> tuple[np.ndarray, np.float32]:
        mx = np.float32(np.amax(np.abs(v)))
        if float(mx) <= 1e-12:
            return np.zeros_like(v, dtype=np.int8), np.float32(0.0)
        sc = np.float32(mx / np.float32(127.0))
        inv = np.float32(np.float32(127.0) / mx)
        scaled = v * inv
        q = np.clip(
            np.where(scaled >= 0, np.trunc(scaled + np.float32(0.5)), np.trunc(scaled - np.float32(0.5))),
            -127,
            127,
        ).astype(np.int8)
        return q, sc

    def py_quant_sim_actor(obs_1290) -> list[float]:
        x0 = np.asarray(obs_1290, dtype=np.float32)
        goal_t0 = x0[57:69].copy()
        x1 = x0[obs_perm] * obs_sign
        h0 = (x0 - obs_mean) / obs_std
        h1 = (x1 - obs_mean) / obs_std
        for idx, (wq, ws, b) in enumerate(layers):
            q0, s0 = quant_vec(h0)
            q1, s1 = quant_vec(h1)
            acc0 = (wq.astype(np.int32) @ q0.astype(np.int32)).astype(np.float32)
            acc1 = (wq.astype(np.int32) @ q1.astype(np.int32)).astype(np.float32)
            z0 = b + acc0 * (ws * s0)
            z1 = b + acc1 * (ws * s1)
            if idx < 3:
                h0 = np.where(z0 >= 0, z0, np.expm1(z0)).astype(np.float32)
                h1 = np.where(z1 >= 0, z1, np.expm1(z1)).astype(np.float32)
            else:
                y0 = np.tanh(z0)
                y1 = np.tanh(z1)
        res = np.float32(0.5) * (y0 + y1[act_perm] * act_sign)
        return np.clip(goal_t0 + np.float32(0.43) * res, -1.0, 1.0).tolist()

    manifold = PoseManifold()
    proc = subprocess.Popen(
        [str(cli_bin), "--trace-stdin"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None

    scenarios = [
        ("4-leg sit transition", STAND_ANGLES_DEG, SIT_ANGLES_DEG, 0xF, 0.75, 65),
        (
            "3-leg FR wave lift",
            STAND_ANGLES_DEG,
            [0.0, -5.46, -62.08, 0.0, -5.46, -62.08, 0.0, -5.46, -62.08, 12.0, 38.0, -14.0],
            0x7,
            0.85,
            65,
        ),
        ("toggle-boundary stretch->stand", [0.0, 118.0, 55.0] * 4, STAND_ANGLES_DEG, 0xF, 1.0, 75),
    ]

    for name, start_raw, goal_raw, sup_mask, spd, n_steps in scenarios:
        start_deg, prev_act = manifold.project_angles_deg(start_raw)
        goal_deg, goal_foot = manifold.project_angles_deg(goal_raw)
        cmd_q_rad = torch.tensor(start_deg, dtype=torch.float64).reshape(1, 12) * (math.pi / 180.0)
        hist = PoseObservationHistory()

        proc.stdin.write("INIT " + " ".join(f"{v:.9g}" for v in start_raw) + "\n")
        proc.stdin.flush()
        init_line = proc.stdout.readline().strip().split()
        assert init_line[0] == "INIT_OK"

        plant_py = np.array(start_deg, dtype=np.float64)
        plant_c = np.array(start_deg, dtype=np.float64)
        vel_py = np.zeros(12, dtype=np.float64)
        vel_c = np.zeros(12, dtype=np.float64)
        sup_list = [1.0 if ((sup_mask >> l) & 1) else 0.0 for l in range(4)]

        max_diff = 0.0
        for step in range(n_steps):
            t_s = step * 0.02
            usable_mask = 0xFDF
            usable_flags = [bool((usable_mask >> j) & 1) for j in range(12)]
            quat = [0.998, 0.03 * math.sin(t_s * 3.0), -0.04 * math.cos(t_s * 2.0), 0.01]
            qn = math.sqrt(sum(q * q for q in quat))
            quat = [q / qn for q in quat]
            gyro = [0.12 * math.cos(t_s * 3.0), -0.15 * math.sin(t_s * 2.0), 0.02]
            accel = [0.2, -0.1, 9.79]

            tracked_py = (cmd_q_rad[0] * (180.0 / math.pi)).tolist()
            feat_py = assemble_pose_features(
                measured_deg=plant_py.tolist(),
                commanded_deg=tracked_py,
                velocity_deg_s=vel_py.tolist(),
                usable_flags=usable_flags,
                orientation_wxyz=quat,
                angular_rate_rad_s=gyro,
                acceleration_m_s2=accel,
                goal_joint_deg=goal_deg,
                goal_foot_norm=goal_foot,
                leg_support=sup_list,
                speed_scale=spd,
                previous_action=prev_act,
            )
            obs_vec = hist.push_and_project(t_s, feat_py)
            raw_act = py_quant_sim_actor(obs_vec)
            cmd_q_rad, prev_act, _ = manifold.step_host_command(raw_act, cmd_q_rad, speed_scale=spd)
            py_cmd_deg = (cmd_q_rad[0] * (180.0 / math.pi)).numpy()

            step_msg = (
                f"STEP {t_s:.9g} {usable_mask} "
                + " ".join(f"{v:.9g}" for v in plant_c)
                + " "
                + " ".join(f"{v:.9g}" for v in vel_c)
                + " "
                + " ".join(f"{v:.9g}" for v in quat)
                + " "
                + " ".join(f"{v:.9g}" for v in gyro)
                + " "
                + " ".join(f"{v:.9g}" for v in accel)
                + " "
                + " ".join(f"{v:.9g}" for v in goal_deg)
                + " "
                + " ".join(f"{v:.9g}" for v in goal_foot)
                + f" {sup_mask} {spd:.9g}\n"
            )
            proc.stdin.write(step_msg)
            proc.stdin.flush()
            out = proc.stdout.readline().strip().split()
            assert out[0] == "CMD"
            c_cmd_deg = np.array([float(x) for x in out[1:13]], dtype=np.float64)

            diff = float(np.amax(np.abs(py_cmd_deg - c_cmd_deg)))
            max_diff = max(max_diff, diff)

            next_py = plant_py + 0.42 * (py_cmd_deg - plant_py)
            vel_py = (next_py - plant_py) / 0.02
            plant_py = next_py

            next_c = plant_c + 0.42 * (c_cmd_deg - plant_c)
            vel_c = (next_c - plant_c) / 0.02
            plant_c = next_c

        assert max_diff < 0.25, f"Exceeded 0.25 deg parity gate on {name}: {max_diff:.6f} deg"

    proc.stdin.close()
    assert proc.wait() == 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
