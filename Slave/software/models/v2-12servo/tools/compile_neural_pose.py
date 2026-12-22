"""Compile quantized NeuralPose v10 policy weights for on-chip ESP32-P4 control.

Standard Python only so both host CMake and ESP-IDF builds run without extra
packages. Supports importing a trained NeuralPose policy.onnx into the tracked
compact int8 binary (motions/neural_pose/policy.bin + manifest.json) and
emitting neural_pose_data.c for ainekio_v2_motion.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import struct

OBS_SIZE = 1290
OBS_STRIDE = 1312  # 41 * 32-byte PIE SIMD blocks (zero-padded at [1290..1311])
MAX_H0 = 512
MAX_H1 = 256
MAX_H2 = 128
ACTIONS = 12


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def _read_signed_varint64(buf: bytes, pos: int) -> tuple[int, int]:
    val, pos = _read_varint(buf, pos)
    if val >= (1 << 63):
        val -= 1 << 64
    return val, pos


def _parse_fields(buf: bytes):
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field, wtype = tag >> 3, tag & 7
        if wtype == 0:
            val, pos = _read_varint(buf, pos)
        elif wtype == 1:
            val = buf[pos : pos + 8]
            pos += 8
        elif wtype == 2:
            ln, pos = _read_varint(buf, pos)
            val = buf[pos : pos + ln]
            pos += ln
        elif wtype == 5:
            val = buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wtype}")
        yield field, wtype, val


def load_onnx_tensors(onnx_path: Path) -> tuple[dict[str, tuple[int, list[int], list]], dict[str, str]]:
    data = onnx_path.read_bytes()
    tensors: dict[str, tuple[int, list[int], list]] = {}
    meta: dict[str, str] = {}
    for f, _, v in _parse_fields(data):
        if f == 14:  # metadata_props
            k = ""
            val = ""
            for mf, mw, mv in _parse_fields(v):
                if mf == 1 and mw == 2:
                    k = mv.decode("utf-8")
                elif mf == 2 and mw == 2:
                    val = mv.decode("utf-8")
            if k:
                meta[k] = val
        elif f == 7:  # graph
            for gf, _, gv in _parse_fields(v):
                if gf == 5:  # initializer (TensorProto)
                    dims: list[int] = []
                    dtype = 0
                    name = ""
                    raw = None
                    floats: list[float] = []
                    int64s: list[int] = []
                    for tf, tw, tv in _parse_fields(gv):
                        if tf == 1 and tw == 0:
                            dims.append(int(tv))
                        elif tf == 2 and tw == 0:
                            dtype = int(tv)
                        elif tf == 4 and tw == 2:
                            count = len(tv) // 4
                            floats.extend(struct.unpack(f"<{count}f", tv))
                        elif tf == 4 and tw == 5:
                            floats.append(struct.unpack("<f", tv)[0])
                        elif tf == 7 and tw == 2:
                            p = 0
                            while p < len(tv):
                                iv, p = _read_signed_varint64(tv, p)
                                int64s.append(iv)
                        elif tf == 7 and tw == 0:
                            iv = int(tv)
                            if iv >= (1 << 63):
                                iv -= 1 << 64
                            int64s.append(iv)
                        elif tf == 8 and tw == 2:
                            name = tv.decode("utf-8")
                        elif tf == 9 and tw == 2:
                            raw = tv
                    if raw is not None:
                        if dtype == 7:  # INT64
                            count = len(raw) // 8
                            vals = list(struct.unpack(f"<{count}q", raw))
                        elif dtype == 1 or dtype == 0:  # FLOAT
                            count = len(raw) // 4
                            vals = list(struct.unpack(f"<{count}f", raw))
                        else:
                            raise ValueError(f"Unsupported ONNX tensor dtype {dtype} for {name}")
                    else:
                        vals = int64s if dtype == 7 else floats
                    tensors[name] = (dtype, dims, vals)
    return tensors, meta


def quantize_matrix(values: list[float], rows: int, cols: int) -> tuple[bytes, list[float]]:
    if len(values) != rows * cols:
        raise ValueError(f"Expected {rows * cols} weights, got {len(values)}")
    q_bytes = bytearray(rows * cols)
    scales: list[float] = []
    for r in range(rows):
        row = values[r * cols : (r + 1) * cols]
        max_abs = 0.0
        for x in row:
            if not math.isfinite(x):
                raise ValueError("Non-finite weight in NeuralPose ONNX export")
            ax = abs(x)
            if ax > max_abs:
                max_abs = ax
        if max_abs == 0.0:
            scales.append(1.0)
            continue
        scale = max_abs / 127.0
        scales.append(scale)
        base = r * cols
        for c, x in enumerate(row):
            q = int(round(x / scale))
            if q < -127:
                q = -127
            elif q > 127:
                q = 127
            q_bytes[base + c] = q & 0xFF
    return bytes(q_bytes), scales


def _resolve_std_tensor(tensors: dict[str, tuple[int, list[int], list]]) -> list[float]:
    if "obs_normalizer._std" in tensors:
        return [float(x) for x in tensors["obs_normalizer._std"][2]]
    candidates = [
        (k, v[2])
        for k, v in tensors.items()
        if k.startswith("onnx::Div_") and len(v[2]) == OBS_SIZE and v[0] == 1
    ]
    if len(candidates) != 1:
        raise ValueError(f"Could not uniquely locate obs_std initializer (found {[c[0] for c in candidates]})")
    return [float(x) for x in candidates[0][1]]


def import_onnx(onnx_path: Path, root: Path) -> None:
    tensors, meta = load_onnx_tensors(onnx_path)
    if "ainekio_foot_scale_mm" in meta:
        parts = [float(x) for x in meta["ainekio_foot_scale_mm"].split(",")]
        action_scale_mm = (parts[0], parts[1], parts[2])
    else:
        action_scale_mm = (95.0, 155.0, 180.0)
    residual_scale = float(meta.get("ainekio_residual_scale", "0.43"))

    obs_mean = [float(x) for x in tensors["obs_normalizer._mean"][2]]
    obs_std = _resolve_std_tensor(tensors)
    if len(obs_mean) != OBS_SIZE or len(obs_std) != OBS_SIZE:
        raise ValueError(f"Unexpected normalizer lengths {len(obs_mean)}/{len(obs_std)}")

    obs_perm = [int(x) for x in tensors["obs_mirror_perm"][2]]
    obs_sign = [int(round(float(x))) for x in tensors["obs_mirror_sign"][2]]
    act_perm = [int(x) for x in tensors["act_mirror_perm"][2]]
    act_sign = [int(round(float(x))) for x in tensors["act_mirror_sign"][2]]
    if len(obs_perm) != OBS_SIZE or any(p < 0 or p >= OBS_SIZE for p in obs_perm):
        raise ValueError("Invalid obs_mirror_perm in NeuralPose ONNX")
    if len(obs_sign) != OBS_SIZE or any(s not in (-1, 1) for s in obs_sign):
        raise ValueError("Invalid obs_mirror_sign in NeuralPose ONNX")
    if len(act_perm) != ACTIONS or any(p < 0 or p >= ACTIONS for p in act_perm):
        raise ValueError("Invalid act_mirror_perm in NeuralPose ONNX")
    if len(act_sign) != ACTIONS or any(s not in (-1, 1) for s in act_sign):
        raise ValueError("Invalid act_mirror_sign in NeuralPose ONNX")

    _, w0_dims, w0 = tensors["mlp.0.weight"]
    _, _, b0 = tensors["mlp.0.bias"]
    _, w1_dims, w1 = tensors["mlp.2.weight"]
    _, _, b1 = tensors["mlp.2.bias"]
    _, w2_dims, w2 = tensors["mlp.4.weight"]
    _, _, b2 = tensors["mlp.4.bias"]
    _, w3_dims, w3 = tensors["mlp.6.weight"]
    _, _, b3 = tensors["mlp.6.bias"]

    h0, in0 = w0_dims
    h1, in1 = w1_dims
    h2, in2 = w2_dims
    out3, in3 = w3_dims
    if in0 != OBS_SIZE or in1 != h0 or in2 != h1 or in3 != h2 or out3 != ACTIONS:
        raise ValueError(f"Incompatible MLP dimensions: {w0_dims} -> {w1_dims} -> {w2_dims} -> {w3_dims}")
    if h0 > MAX_H0 or h1 > MAX_H1 or h2 > MAX_H2:
        raise ValueError(f"Hidden dimensions ({h0}, {h1}, {h2}) exceed maximum ({MAX_H0}, {MAX_H1}, {MAX_H2})")

    q0, s0 = quantize_matrix(w0, h0, OBS_SIZE)
    q1, s1 = quantize_matrix(w1, h1, h0)
    q2, s2 = quantize_matrix(w2, h2, h1)
    q3, s3 = quantize_matrix(w3, ACTIONS, h2)

    dest_dir = root / "motions" / "neural_pose"
    dest_dir.mkdir(parents=True, exist_ok=True)
    bin_path = dest_dir / "policy.bin"
    with bin_path.open("wb") as f:
        f.write(struct.pack(f"<{OBS_SIZE}f", *obs_mean))
        f.write(struct.pack(f"<{OBS_SIZE}f", *obs_std))
        f.write(struct.pack(f"<{OBS_SIZE}H", *obs_perm))
        f.write(struct.pack(f"<{OBS_SIZE}b", *obs_sign))
        f.write(struct.pack(f"<{ACTIONS}B", *act_perm))
        f.write(struct.pack(f"<{ACTIONS}b", *act_sign))
        f.write(struct.pack(f"<{h0}f", *s0))
        f.write(struct.pack(f"<{h0}f", *b0))
        f.write(q0)
        f.write(struct.pack(f"<{h1}f", *s1))
        f.write(struct.pack(f"<{h1}f", *b1))
        f.write(q1)
        f.write(struct.pack(f"<{h2}f", *s2))
        f.write(struct.pack(f"<{h2}f", *b2))
        f.write(q2)
        f.write(struct.pack(f"<{ACTIONS}f", *s3))
        f.write(struct.pack(f"<{ACTIONS}f", *b3))
        f.write(q3)

    manifest = {
        "schema": meta.get("ainekio_schema", "ainekio-neural-pose-v1"),
        "action": meta.get("ainekio_action", "normalized-pose-foot-offsets-v1"),
        "source_onnx_sha256": hashlib.sha256(onnx_path.read_bytes()).hexdigest(),
        "checkpoint_sha256": meta.get("checkpoint_sha256", ""),
        "policy_bin_sha256": hashlib.sha256(bin_path.read_bytes()).hexdigest(),
        "hidden_dims": [h0, h1, h2],
        "action_scale_mm": list(action_scale_mm),
        "residual_scale": residual_scale,
    }
    (dest_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def _fmt_floats(values: list[float] | tuple[float, ...], per_line: int = 12) -> str:
    parts = [f"{v:.9g}" if math.isfinite(v) else "0.0" for v in values]
    lines = [",".join(parts[i : i + per_line]) for i in range(0, len(parts), per_line)]
    return "{\n" + ",\n".join(lines) + "\n}"


def _fmt_ints(values: list[int] | tuple[int, ...], per_line: int = 24) -> str:
    parts = [str(int(v)) for v in values]
    lines = [",".join(parts[i : i + per_line]) for i in range(0, len(parts), per_line)]
    return "{\n" + ",\n".join(lines) + "\n}"


def _fmt_int8_rows_padded(raw: bytes, rows: int, cols: int, stride: int) -> str:
    pad_zeros = stride - cols
    pad_suffix = ("," + ",".join(["0"] * pad_zeros)) if pad_zeros > 0 else ""
    row_strs: list[str] = []
    for r in range(rows):
        vals = struct.unpack_from(f"<{cols}b", raw, r * cols)
        row_strs.append("{" + ",".join(str(x) for x in vals) + pad_suffix + "}")
    return "{\n" + ",\n".join(row_strs) + "\n}"


def generate(root: Path, out: Path) -> None:
    src_dir = root / "motions" / "neural_pose"
    manifest = json.loads((src_dir / "manifest.json").read_text())
    bin_bytes = (src_dir / "policy.bin").read_bytes()
    if hashlib.sha256(bin_bytes).hexdigest() != manifest["policy_bin_sha256"]:
        raise ValueError("motions/neural_pose/policy.bin SHA-256 does not match manifest.json")
    h0, h1, h2 = (int(x) for x in manifest["hidden_dims"])
    if (h0, h1, h2) != (MAX_H0, MAX_H1, MAX_H2):
        raise ValueError(f"Expected hidden_dims {[MAX_H0, MAX_H1, MAX_H2]}, got {[h0, h1, h2]}")
    action_scale = [float(x) for x in manifest["action_scale_mm"]]
    if len(action_scale) != 3 or any(not math.isfinite(x) or x <= 0 for x in action_scale):
        raise ValueError("Invalid action_scale_mm in motions/neural_pose/manifest.json")
    residual_scale = float(manifest["residual_scale"])
    if not math.isfinite(residual_scale) or residual_scale <= 0.0 or residual_scale > 2.0:
        raise ValueError("Invalid residual_scale in motions/neural_pose/manifest.json")

    pos = 0
    obs_mean = struct.unpack_from(f"<{OBS_SIZE}f", bin_bytes, pos)
    pos += OBS_SIZE * 4
    obs_std = struct.unpack_from(f"<{OBS_SIZE}f", bin_bytes, pos)
    pos += OBS_SIZE * 4
    obs_perm = struct.unpack_from(f"<{OBS_SIZE}H", bin_bytes, pos)
    pos += OBS_SIZE * 2
    obs_sign = struct.unpack_from(f"<{OBS_SIZE}b", bin_bytes, pos)
    pos += OBS_SIZE
    act_perm = struct.unpack_from(f"<{ACTIONS}B", bin_bytes, pos)
    pos += ACTIONS
    act_sign = struct.unpack_from(f"<{ACTIONS}b", bin_bytes, pos)
    pos += ACTIONS

    s0 = struct.unpack_from(f"<{h0}f", bin_bytes, pos)
    pos += h0 * 4
    b0 = struct.unpack_from(f"<{h0}f", bin_bytes, pos)
    pos += h0 * 4
    q0 = bin_bytes[pos : pos + h0 * OBS_SIZE]
    pos += h0 * OBS_SIZE

    s1 = struct.unpack_from(f"<{h1}f", bin_bytes, pos)
    pos += h1 * 4
    b1 = struct.unpack_from(f"<{h1}f", bin_bytes, pos)
    pos += h1 * 4
    q1 = bin_bytes[pos : pos + h1 * h0]
    pos += h1 * h0

    s2 = struct.unpack_from(f"<{h2}f", bin_bytes, pos)
    pos += h2 * 4
    b2 = struct.unpack_from(f"<{h2}f", bin_bytes, pos)
    pos += h2 * 4
    q2 = bin_bytes[pos : pos + h2 * h1]
    pos += h2 * h1

    s3 = struct.unpack_from(f"<{ACTIONS}f", bin_bytes, pos)
    pos += ACTIONS * 4
    b3 = struct.unpack_from(f"<{ACTIONS}f", bin_bytes, pos)
    pos += ACTIONS * 4
    q3 = bin_bytes[pos : pos + ACTIONS * h2]
    pos += ACTIONS * h2

    if pos != len(bin_bytes):
        raise ValueError(f"Trailing bytes in motions/neural_pose/policy.bin ({pos} != {len(bin_bytes)})")

    out.mkdir(parents=True, exist_ok=True)
    c_src = (
        '#include "ainekio/v2_neural_pose.h"\n\n'
        "const ainekio_v2_neural_pose_model_t ainekio_v2_neural_pose_default_model = {\n"
        f"  .weight0_q = {_fmt_int8_rows_padded(q0, h0, OBS_SIZE, OBS_STRIDE)},\n"
        f"  .weight1_q = {_fmt_int8_rows_padded(q1, h1, h0, h0)},\n"
        f"  .weight2_q = {_fmt_int8_rows_padded(q2, h2, h1, h1)},\n"
        f"  .weight3_q = {_fmt_int8_rows_padded(q3, ACTIONS, h2, h2)},\n"
        f"  .obs_mean = {_fmt_floats(obs_mean)},\n"
        f"  .obs_std = {_fmt_floats(obs_std)},\n"
        f"  .scale0 = {_fmt_floats(s0)},\n"
        f"  .bias0 = {_fmt_floats(b0)},\n"
        f"  .scale1 = {_fmt_floats(s1)},\n"
        f"  .bias1 = {_fmt_floats(b1)},\n"
        f"  .scale2 = {_fmt_floats(s2)},\n"
        f"  .bias2 = {_fmt_floats(b2)},\n"
        f"  .scale3 = {_fmt_floats(s3)},\n"
        f"  .bias3 = {_fmt_floats(b3)},\n"
        f"  .obs_mirror_perm = {_fmt_ints(obs_perm)},\n"
        f"  .obs_mirror_sign = {_fmt_ints(obs_sign)},\n"
        f"  .act_mirror_perm = {_fmt_ints(act_perm)},\n"
        f"  .act_mirror_sign = {_fmt_ints(act_sign)},\n"
        f"  .action_scale_mm = {{{action_scale[0]:.9g}, {action_scale[1]:.9g}, {action_scale[2]:.9g}}},\n"
        f"  .residual_scale = {residual_scale:.9g},\n"
        f"  .h0 = {h0},\n"
        f"  .h1 = {h1},\n"
        f"  .h2 = {h2},\n"
        "};\n"
    )
    (out / "neural_pose_data.c").write_text(c_src)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--onnx", type=Path, help="Import trained NeuralPose policy.onnx into motions/neural_pose/")
    parser.add_argument("--out", type=Path, help="Generate neural_pose_data.c into target build directory")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if args.onnx is not None:
        import_onnx(args.onnx.resolve(), root)
    if args.out is not None:
        generate(root, args.out.resolve())
    if args.onnx is None and args.out is None:
        parser.error("Specify --onnx and/or --out")


if __name__ == "__main__":
    main()
