"""Physics-verified Full-ROM `freestyle-dsl-v1` 15,000-row curriculum builder, consistency verifier & MuJoCo/I2t oracle.

Implements:
  1. `HeadlessMuJoCoOracle`: 500 Hz MG90S torque-speed MuJoCo `v2_lab` + exact ESP32-P4 `I²t` thermal
     overload integrator across `stand`, `sit`, `crouch`, and `prone`, including hybrid `step` (`gait`)
     entry/handoff verification and full 12-DoF physical kinematics vector extraction.
  2. `verify_text_dsl_consistency`: Automated semantic & syntactic consistency gate verifying limb side
     (`left`/`right`/`both`/`hind`), explicit repetition counts (`twice`/`three`/`four`/`six`, etc.),
     speed polarity (`slow` `spd=20..36` vs natural `spd=55..82` vs `fast` `spd=86..98`), `groove`/macro
     verb match (`wag` vs `headshake` vs `bounce` vs `nod`), and calm steady-stance purity before admission.
  3. Production Distribution & Anti-Collapse Quotas (`15,000` rows = `14,000` train + `1,000` OOD val):
     - Clause pyramid: ~25% 1-clause, ~35% 2-clause, ~25% 3-clause, ~15% 4-clause
     - Speed split: ~60% natural mid-range (`spd=55..82`, no tempo adverb) + ~40% expressive extremes
       (`slow` `spd=20..36`, `fast` `spd=86..98`, or within-clip contrast)
     - Stance split: ~48% `stand`, ~25% `sit`, ~20% `crouch`, ~7% `prone` (including ~2.5% steady status holds)
     - Skeleton diversity: >= 3,500 unique DSL command skeletons
     - Dual track: ~9,000 compositional rows + ~6,000 `qwen4-35b-a3b` contrastive teacher rows (`:8080/v1`)
     - Strict OOD `val.jsonl` (`1,000` rows holding out 15 unseen semantic domains + unseen multi-clause pairings)
     - Held-out `eval_novel_60.jsonl` (`60` prompts including all 10 real failed SQLite prompts from the Dec 22 audit).

Usage:
  OMP_NUM_THREADS=1 AINEKIO_POSE_INFERENCE_THREADS=1 CUDA_VISIBLE_DEVICES="" \
      ./build/microduck-training-env/bin/python -m experiments.freestyle.dsl_curriculum --smoke

  OMP_NUM_THREADS=1 AINEKIO_POSE_INFERENCE_THREADS=1 CUDA_VISIBLE_DEVICES="" \
      ./build/microduck-training-env/bin/python -m experiments.freestyle.dsl_curriculum \
      --full-15k --workers 8 \
      --out build/freestyle-dsl-v1-dataset \
      --contract-out experiments/freestyle/artifacts/freestyle-dsl-v1-20261225/dataset
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
MASTER_DIR = str(ROOT / "Master")
if MASTER_DIR not in sys.path:
    sys.path.insert(0, MASTER_DIR)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments.freestyle.compact_wire import DSL_FORMAT, ProgramEncoding, model_query
from experiments.freestyle.face_contract import available_faces, face_tool
from experiments.freestyle.neural_pose.contract import JOINTS, PoseObservationHistory, assemble_pose_features
from experiments.freestyle.neural_pose.executor import DEFAULT_ACTIVE_POLICY
from experiments.freestyle.neural_pose.goals import (
    CROUCH_ANGLES_DEG,
    FREESTYLE_DSL_GBNF_PATH,
    REST_ANGLES_DEG,
    SIT_ANGLES_DEG,
    STAND_ANGLES_DEG,
    PoseManifold,
    _ensure_native_library,
    _fast_numpy_body,
    classify_posture_stance,
    compile_freestyle_dsl,
    compile_goal_segments,
    parse_freestyle_dsl,
    sample_goal_segment_at,
    validate_freestyle_dsl,
)

# Exact firmware thermal constants from `Slave/firmware/esp32p4-wifi6/main/servo_feedback_model.h`
P4_THERMAL_DEADBAND_DEG = 7.0
P4_THERMAL_PROGRESS_SLEW_DEG_S = 12.0
P4_THERMAL_FULL_LOAD_ERROR_SPAN_DEG = 11.0
P4_THERMAL_MAX_DUTY = 1.25
P4_THERMAL_FULL_STALL_TRIP_S = 9.0
P4_THERMAL_COOL_TIME_S = 12.0

DSL_SYSTEM_PROMPT = (
    "Translate the motion request and current stance into a concise freestyle-dsl-v1 choreography. "
    "Preserve the starting stance unless a stance change is requested."
)

STANCE_ANCHORS_DEG: dict[str, tuple[float, ...]] = {
    "stand": STAND_ANGLES_DEG,
    "sit": SIT_ANGLES_DEG,
    "crouch": CROUCH_ANGLES_DEG,
    "prone": REST_ANGLES_DEG,
}


def dsl_to_inline(dsl_text: str) -> str:
    """Format canonical multi-line `freestyle-dsl-v1` as a single-line Simulator `dsl: ...` string."""
    clauses = [ln.strip() for ln in dsl_text.replace(";", "\n").splitlines() if ln.strip()]
    return "dsl: " + "; ".join(clauses)


def step_p4_i2t_thermal_load(
    load: np.ndarray,
    command_deg: np.ndarray,
    measured_deg: np.ndarray,
    velocity_deg_s: np.ndarray,
    dt_s: float = 0.02,
) -> np.ndarray:
    """Exact vectorized mirror of `ainekio_servo_feedback_step_thermal_load` (`servo_feedback_model.c:100-115`)."""
    signed_error = command_deg - measured_deg
    error_deg = np.abs(signed_error)
    velocity_toward = np.where(
        signed_error > 0.0,
        velocity_deg_s,
        np.where(signed_error < 0.0, -velocity_deg_s, 0.0),
    )
    heating = (error_deg > P4_THERMAL_DEADBAND_DEG) & (velocity_toward < P4_THERMAL_PROGRESS_SLEW_DEG_S)
    duty = np.minimum(
        P4_THERMAL_MAX_DUTY,
        np.maximum(0.0, error_deg - P4_THERMAL_DEADBAND_DEG) / P4_THERMAL_FULL_LOAD_ERROR_SPAN_DEG,
    )
    dt_clamped = min(float(dt_s), 0.1)
    heated = np.minimum(1.0, load + (duty * duty / P4_THERMAL_FULL_STALL_TRIP_S) * dt_clamped)
    cooled = np.maximum(0.0, load - float(dt_s) / P4_THERMAL_COOL_TIME_S)
    return np.where(heating, heated, cooled)


def make_stance_observation(stance: str) -> dict:
    angles = STANCE_ANCHORS_DEG[stance]
    pitch = 16.0 if stance == "sit" else 0.0
    half_p = math.radians(-pitch * 0.5)
    quat = [math.cos(half_p), 0.0, math.sin(half_p), 0.0]
    return {
        "model": "v2-12servo",
        "joints": {
            j: {
                "model_deg": float(angles[i]),
                "filtered_model_deg": float(angles[i]),
                "commanded_model_deg": float(angles[i]),
                "home_deg": float(STAND_ANGLES_DEG[i]),
                "velocity_deg_s": 0.0,
                "calibrated": True,
                "in_calibrated_range": True,
                "feedback_usable": True,
                "feedback_faults": [],
            }
            for i, j in enumerate(JOINTS)
        },
        "imu": {
            "available": True,
            "fresh": True,
            "orientation_wxyz": quat,
            "angular_rate_rad_s": [0.0, 0.0, 0.0],
            "acceleration_m_s2": [0.0, 0.0, 9.81],
            "derived_orientation": {"roll_degrees": 0.0, "pitch_degrees": pitch},
        },
    }


def extract_dsl_structural_metadata(dsl_text: str, initial_stance: str = "stand") -> dict[str, object]:
    """Parse canonical `freestyle-dsl-v1` statements and extract exact structural, parameter & skeleton metadata."""
    stmts = parse_freestyle_dsl(dsl_text)
    skel_tokens: list[str] = []
    fine_skel_tokens: list[str] = []
    spd_values: list[float] = []
    active_spd_values: list[float] = []
    hz_values: list[float] = []
    n_values: list[int] = []
    cmd_names: list[str] = []
    groove_kinds: list[str] = []
    legs_used: set[str] = set()
    cmd_max_paw_z = 0.0
    cmd_pitches: list[float] = [0.0]
    cmd_rolls: list[float] = [0.0]
    cmd_yaws: list[float] = [0.0]
    cmd_dzs: list[float] = [0.0]
    uses_hind_leg = False
    uses_front_leg = False
    uses_shrug = False
    uses_step = False
    uses_multi_knot_paw_via = False
    motion_beats = 0
    non_step_motions = 0
    prev_was_paw_via = False

    default_hz_groove = {
        "wag": 2.2,
        "wiggle": 2.0,
        "bounce": 1.8,
        "sway": 1.1,
        "shiver": 3.4,
        "breathe": 0.65,
        "nod": 1.6,
        "headshake": 1.8,
    }

    for idx, s in enumerate(stmts):
        cmd = str(s["cmd"])
        args = dict(s.get("args") or {})
        via = bool(s.get("via", False))
        if cmd == "face":
            prev_was_paw_via = False
            continue
        if cmd == "hold":
            skel_tokens.append("hold")
            dur_bucket = "short" if float(s["seconds"]) < 0.45 else ("mid" if float(s["seconds"]) < 0.9 else "long")
            fine_skel_tokens.append(f"hold:{dur_bucket}")
            prev_was_paw_via = False
            continue

        cmd_names.append(cmd)
        spd = float(args.get("spd", 70.0))
        spd_values.append(spd)
        spd_tier = "slow" if spd <= 38.0 else ("fast" if spd >= 85.0 else "mid")
        spd_scale = max(0.42, min(1.25, spd / 70.0))

        is_neutral_reset = (
            idx == len(stmts) - 1
            and cmd == "lean"
            and not via
            and all(abs(float(args.get(k, 0.0))) <= 2.0 for k in ("dx", "dy", "dz", "yaw", "pitch", "roll", "wid"))
        )
        if not is_neutral_reset:
            active_spd_values.append(spd)

        if "n" in args:
            n_values.append(int(args["n"]))

        for axis, acc in (("pitch", cmd_pitches), ("roll", cmd_rolls), ("yaw", cmd_yaws), ("dz", cmd_dzs)):
            if axis in args:
                acc.append(float(args[axis]))

        leg = str(s.get("leg") or "")
        if leg:
            legs_used.add(leg)
        if leg in ("rl", "rr"):
            uses_hind_leg = True
        elif leg in ("fl", "fr", "front"):
            uses_front_leg = True

        if cmd == "shrug":
            uses_shrug = True
            non_step_motions += 1
            motion_beats += 1
            sh_leg = leg or "front"
            legs_used.add(sh_leg)
            n_sh = int(args.get("n", 1))
            n_values.append(n_sh)
            skel_tokens.append(f"shrug:{sh_leg}:{spd_tier}{':via' if via else ''}")
            fine_skel_tokens.append(f"shrug:{sh_leg}:n{n_sh}:{spd_tier}")
            if n_sh >= 2:
                hz_values.append(round(1.6 * spd_scale, 2))
            prev_was_paw_via = False
        elif cmd == "step":
            uses_step = True
            motion_beats += 1
            sdir = str(s["step_dir"])
            n_st = int(args.get("n", 2))
            if "n" not in args:
                n_values.append(n_st)
            skel_tokens.append(f"step:{sdir}:{spd_tier}")
            fine_skel_tokens.append(f"step:{sdir}:n{n_st}:{spd_tier}")
            if sdir in ("turn_l", "turn_r"):
                deg_v = float(args.get("deg", float(n_st) * 25.0))
                cmd_yaws.append(deg_v if sdir == "turn_l" else -deg_v)
            prev_was_paw_via = False
        elif cmd == "paw":
            non_step_motions += 1
            has_osc = ("n" in args) or any(abs(float(args.get(ax, 0.0))) > 1e-6 for ax in ("ox", "oy", "oz"))
            z_req = float(args.get("z", 28.0)) + abs(float(args.get("oz", 0.0)))
            cmd_max_paw_z = max(cmd_max_paw_z, z_req)
            z_band = "hi" if z_req >= 68.0 else ("mid" if z_req >= 32.0 else "lo")
            if has_osc:
                hz_values.append(float(args["hz"]) if "hz" in args else round(1.5 * spd_scale, 2))
            if prev_was_paw_via:
                uses_multi_knot_paw_via = True
            else:
                motion_beats += 1
            prev_was_paw_via = via and (not has_osc)
            skel_tokens.append(f"paw:{leg}:{z_band}{':osc' if has_osc else ''}:{spd_tier}{':via' if via else ''}")
            fine_skel_tokens.append(f"paw:{leg}:{z_band}{':osc' if has_osc else ''}:{spd_tier}{':via' if via else ''}")
        elif cmd == "stir":
            non_step_motions += 1
            motion_beats += 1
            z_req = float(args.get("z", 34.0)) + 0.35 * float(args.get("r", 10.0))
            cmd_max_paw_z = max(cmd_max_paw_z, z_req)
            z_band = "hi" if z_req >= 60.0 else "mid"
            hz_values.append(float(args["hz"]) if "hz" in args else round(1.5 * spd_scale, 2))
            skel_tokens.append(f"stir:{leg}:{z_band}:{spd_tier}")
            fine_skel_tokens.append(f"stir:{leg}:{z_band}:n{int(args.get('n',3))}:{spd_tier}")
            prev_was_paw_via = False
        elif cmd in ("stomp", "tap", "wave", "scratch"):
            non_step_motions += 1
            motion_beats += 1
            amp_v = float(args.get("amp", 22.0 if cmd in ("stomp", "wave") else (18.0 if cmd == "tap" else 20.0)))
            if "z" in args:
                z_v = float(args["z"])
            elif cmd == "wave":
                z_v = 50.0
            elif cmd == "stomp":
                z_v = max(12.0, min(64.0, 1.55 * amp_v))
            elif cmd == "tap":
                z_v = max(6.0, min(54.0, amp_v))
            else:
                z_v = 18.0
            cmd_max_paw_z = max(cmd_max_paw_z, z_v)
            base_hz = 2.2 if cmd == "tap" else 1.7
            hz_values.append(float(args["hz"]) if "hz" in args else round(base_hz * spd_scale, 2))
            n_lv = int(args.get("n", 2))
            if "n" not in args:
                n_values.append(n_lv)
            skel_tokens.append(f"{cmd}:{leg}:n{n_lv}:{spd_tier}")
            fine_skel_tokens.append(f"{cmd}:{leg}:n{n_lv}:{spd_tier}")
            prev_was_paw_via = False
        elif cmd == "knead":
            non_step_motions += 1
            motion_beats += 1
            legs_used.add("front")
            cmd_max_paw_z = max(cmd_max_paw_z, float(args.get("amp", 16.0)))
            hz_values.append(float(args["hz"]) if "hz" in args else round(1.5 * spd_scale, 2))
            n_kn = int(args.get("n", 3))
            if "n" not in args:
                n_values.append(n_kn)
            skel_tokens.append(f"knead:n{n_kn}:{spd_tier}")
            fine_skel_tokens.append(f"knead:n{n_kn}:{spd_tier}")
            prev_was_paw_via = False
        elif cmd == "groove":
            non_step_motions += 1
            motion_beats += 1
            g_name = str(s["groove"])
            groove_kinds.append(g_name)
            g_hz = float(args["hz"]) if "hz" in args else round(default_hz_groove.get(g_name, 1.8) * spd_scale, 2)
            hz_values.append(g_hz)
            n_gr = int(args.get("n", 3))
            if "n" not in args:
                n_values.append(n_gr)
            skel_tokens.append(f"groove:{g_name}:n{n_gr}:{spd_tier}")
            fine_skel_tokens.append(f"groove:{g_name}:n{n_gr}:{spd_tier}")
            prev_was_paw_via = False
        elif cmd in ("bow", "stretch", "arch"):
            non_step_motions += 1
            motion_beats += 1
            skel_tokens.append(f"{cmd}:{spd_tier}{':via' if via else ''}")
            fine_skel_tokens.append(f"{cmd}:{spd_tier}{':via' if via else ''}")
            prev_was_paw_via = False
        elif cmd == "stance":
            st_t = str(s["stance"])
            st_norm = "prone" if st_t in ("rest", "lay_down") else st_t
            is_end_same_stance_reset = (idx >= len(stmts) - 2) and (st_norm == initial_stance)
            if not is_end_same_stance_reset:
                motion_beats += 1
            non_step_motions += 1
            skel_tokens.append(f"stance:{st_t}")
            fine_skel_tokens.append(f"stance:{st_t}:{spd_tier}")
            prev_was_paw_via = False
        elif cmd in ("lean", "crouch"):
            non_step_motions += 1
            if not is_neutral_reset and not (idx > 0 and skel_tokens and skel_tokens[-1].endswith(":via") and skel_tokens[-1].startswith(("lean:", "crouch:"))):
                motion_beats += 1
            p_v = float(args.get("pitch", 0.0))
            y_v = float(args.get("yaw", 0.0))
            r_v = float(args.get("roll", 0.0))
            dz_v = float(args.get("dz", 0.0))
            att_tag = "reset" if is_neutral_reset else (
                f"{'p+' if p_v > 4 else ('p-' if p_v < -4 else '')}"
                f"{'y' if abs(y_v) > 4 else ''}"
                f"{'r' if abs(r_v) > 4 else ''}"
                f"{'z-' if dz_v < -5 else ('z+' if dz_v > 4 else '')}"
                or "center"
            )
            skel_tokens.append(f"{cmd}:{att_tag}:{spd_tier}{':via' if via else ''}")
            fine_skel_tokens.append(f"{cmd}:{att_tag}:{spd_tier}{':via' if via else ''}")
            prev_was_paw_via = False

    clause_count = max(1, min(4, motion_beats))
    if not spd_values:
        spd_values = [70.0]
    if not active_spd_values:
        active_spd_values = list(spd_values)

    min_act_spd = min(active_spd_values)
    max_act_spd = max(active_spd_values)
    if min_act_spd <= 38.0 and max_act_spd >= 84.0:
        speed_bucket = "contrast"
    elif min_act_spd <= 38.0:
        speed_bucket = "slow"
    elif max_act_spd >= 86.0:
        speed_bucket = "fast"
    else:
        speed_bucket = "natural"

    return {
        "skeleton": ">".join(skel_tokens) if skel_tokens else "face_only",
        "fine_skeleton": ">".join(fine_skel_tokens) if fine_skel_tokens else "face_only",
        "clause_count": clause_count,
        "motion_beats": motion_beats,
        "non_step_motions": non_step_motions,
        "cmd_names": cmd_names,
        "groove_kinds": groove_kinds,
        "legs_used": sorted(legs_used),
        "n_values": n_values,
        "spd_values": [round(v, 1) for v in spd_values],
        "active_spd_values": [round(v, 1) for v in active_spd_values],
        "min_spd": round(min(spd_values), 1),
        "max_spd": round(max(spd_values), 1),
        "min_active_spd": round(min_act_spd, 1),
        "max_active_spd": round(max_act_spd, 1),
        "mean_spd": round(sum(active_spd_values) / len(active_spd_values), 1),
        "speed_bucket": speed_bucket,
        "hz_values": [round(v, 2) for v in hz_values],
        "min_hz": round(min(hz_values), 2) if hz_values else None,
        "max_hz": round(max(hz_values), 2) if hz_values else None,
        "cmd_max_paw_z_mm": round(cmd_max_paw_z, 1),
        "cmd_min_pitch_deg": round(min(cmd_pitches), 1),
        "cmd_max_pitch_deg": round(max(cmd_pitches), 1),
        "cmd_min_dz_mm": round(min(cmd_dzs), 1),
        "cmd_max_dz_mm": round(max(cmd_dzs), 1),
        "uses_hind_leg": uses_hind_leg,
        "uses_front_leg": uses_front_leg,
        "uses_shrug": uses_shrug,
        "uses_step": uses_step,
        "uses_multi_knot_paw_via": uses_multi_knot_paw_via,
    }


# ---------------------------------------------------------------------------
# Automated Text-vs-DSL Semantic & Structural Consistency Gate
# ---------------------------------------------------------------------------

_SLOW_CUE_RE = re.compile(
    r"\b(slow|slowly|slower|gentle|gently|hesitant|hesitantly|sleepy|sleepily|lazy|lazily|"
    r"glacial|cautious|cautiously|drowsy|drowsily|reluctant|reluctantly|timid|timidly|"
    r"delicate|delicately|calm|calmly|softly|dismissive|dismissively|unhurried|weary|wearily)\b"
)
_FAST_CUE_RE = re.compile(
    r"\b(fast|rapid|rapidly|snappy|snappily|explosive|explosively|frantic|frantically|"
    r"furious|furiously|vigorous|vigorously|lightning|energetic|energetically|wild|wildly|"
    r"brisk|briskly|quick|quickly|fierce|fiercely|hard|ecstatic|powerhouse|sharp|sharply|urgent|urgently)\b"
)

_EXPLICIT_COUNT_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"\b(twice|two\s+times|2\s+times|two\s+(?:stomps|taps|waves|nods|bounces|shrugs|kicks|kneads|steps|circles))\b"), 2),
    (re.compile(r"\b(three\s+times|3\s+times|thrice|three\s+(?:stomps|taps|waves|nods|bounces|wags|scratches|kneads|steps|circles)|3\s+(?:stomps|steps|kneads))\b"), 3),
    (re.compile(r"\b(four\s+times|4\s+times|four\s+(?:stomps|taps|waves|nods|bounces|wags|scratches|kneads|steps|plunges))\b"), 4),
    (re.compile(r"\b(five\s+times|5\s+times|five\s+(?:stomps|taps|waves|wags|scratches|kneads))\b"), 5),
    (re.compile(r"\b(six\s+times|6\s+times|six\s+kneads|6\s+kneads)\b"), 6),
    (re.compile(r"\b(seven\s+times|7\s+times)\b"), 7),
    (re.compile(r"\b(eight\s+times|8\s+times)\b"), 8),
)


def verify_text_dsl_consistency(
    request_text: str,
    dsl_text: str,
    *,
    initial_stance: str = "stand",
    is_steady_hold: bool = False,
    strict_unmarked_speed: bool = True,
) -> tuple[bool, str]:
    """Deterministically reject any candidate whose prompt wording contradicts its target DSL."""
    low = request_text.lower()
    meta = extract_dsl_structural_metadata(dsl_text, initial_stance=initial_stance)
    cmds = set(meta["cmd_names"])  # type: ignore[arg-type]
    grooves = set(meta["groove_kinds"])  # type: ignore[arg-type]
    legs = set(meta["legs_used"])  # type: ignore[arg-type]
    n_vals = set(meta["n_values"])  # type: ignore[arg-type]
    stmts = parse_freestyle_dsl(dsl_text)

    # 0. Pure natural-language prompt check (forbid leaked DSL key=value syntax in user prompts)
    if re.search(r"\b(dx|dy|dz|wid|spd|hz|amp|pitch|roll|yaw|ox|oy|oz|z|x|y|r|n)=\s*-?\d", low) or re.search(
        r"\bpaw\s*(?:\.\.\.\s*)?via\b", low
    ):
        return False, "leaked_dsl_syntax_in_request"

    # 1. Steady status-narration purity check
    if is_steady_hold:
        forbidden_steady = {"knead", "stir", "stomp", "tap", "wave", "scratch", "step", "bow", "stretch", "arch"}
        if cmds & forbidden_steady or (grooves - {"breathe", "nod"}):
            return False, "steady_hold_contains_unrequested_gesture"
        return True, "ok"

    # 2. Groove & Macro verb consistency (catches scrambled `wag` vs `headshake` vs `bounce`!)
    asks_headshake = bool(re.search(r"\b(shake\s+your\s+head|head\s*shake|in\s+refusal|decline|disbelief)\b", low))
    asks_wag = bool(re.search(r"\b(wag\s+your\s+hips|tail\s+wag|wag\s+happily|wag\s+joyfully|wagging|hip\s+wag)\b", low))
    asks_bounce = bool(re.search(r"\b(bounce|bounces|bouncing|hop-bounce)\b", low))
    asks_nod = bool(re.search(r"\b(nod|nods|nodding)\b", low))
    asks_shiver = bool(re.search(r"\b(shiver|shivers|shivering|tremble|quiver)\b", low))

    if asks_headshake:
        has_yaw_shake = "headshake" in grooves or sum(1 for s in stmts if s["cmd"] == "lean" and abs(float((s.get("args") or {}).get("yaw", 0.0))) >= 8.0) >= 2
        if not has_yaw_shake:
            return False, "missing_headshake_for_refusal_prompt"
    if asks_wag and "wag" not in grooves and "wiggle" not in grooves:
        return False, "missing_wag_groove"
    if asks_bounce and "bounce" not in grooves:
        return False, "missing_bounce_groove"
    if asks_nod and "nod" not in grooves:
        has_pitch_nod = any(s["cmd"] == "lean" and abs(float((s.get("args") or {}).get("pitch", 0.0))) >= 4.0 for s in stmts)
        if not has_pitch_nod:
            return False, "missing_nod_for_nod_prompt"
    if asks_shiver and "shiver" not in grooves:
        return False, "missing_shiver_groove"
    if "headshake" in grooves and not asks_headshake and (asks_wag or asks_bounce):
        return False, "scrambled_headshake_when_wag_or_bounce_requested"

    if re.search(r"\bshrug(?:s|ging)?\b", low) and "shrug" not in cmds:
        return False, "missing_shrug_cmd"
    if re.search(r"\bstomp(?:s|ing)?\b", low) and "stomp" not in cmds:
        return False, "missing_stomp_cmd"
    if re.search(r"\bknead(?:s|ing)?\b", low) and "knead" not in cmds:
        return False, "missing_knead_cmd"
    if re.search(r"\bbow\b", low) and "bow" not in cmds:
        has_bow_lean = any(s["cmd"] == "lean" and float((s.get("args") or {}).get("pitch", 0.0)) <= -8.0 for s in stmts)
        if not has_bow_lean:
            return False, "missing_bow_cmd"

    # 3. Limb side consistency (`left` vs `right` vs `both` vs `hind`/`back`)
    asks_hind_l = bool(re.search(r"\b(hind\s+left|back\s+left|rear\s+left)\b", low))
    asks_hind_r = bool(re.search(r"\b(hind\s+right|back\s+right|rear\s+right)\b", low))
    asks_any_hind = asks_hind_l or asks_hind_r or bool(re.search(r"\b(hind\s+leg|back\s+leg|rear\s+leg|hind\s+paw|back\s+paw)\b", low))
    if asks_hind_l and "rl" not in legs:
        return False, "missing_rl_for_hind_left"
    if asks_hind_r and "rr" not in legs:
        return False, "missing_rr_for_hind_right"
    if asks_any_hind and not ({"rl", "rr"} & legs):
        return False, "missing_hind_leg_for_hind_prompt"

    asks_left_limb = bool(re.search(r"\b(left\s+paw|left\s+front\s+paw|front[- ]left\s+paw|left\s+hand|left\s+arm|left\s+shoulder)\b", low))
    asks_right_limb = bool(re.search(r"\b(right\s+paw|right\s+front\s+paw|front[- ]right\s+paw|right\s+hand|right\s+arm|right\s+shoulder)\b", low))
    asks_both_front = bool(re.search(r"\b(both\s+front\s+paws|both\s+paws|both\s+arms|both\s+shoulders|two-shoulder)\b", low))

    if asks_left_limb and not asks_right_limb and not ({"fl", "front"} & legs):
        return False, "missing_fl_for_left_limb_prompt"
    if asks_right_limb and not asks_left_limb and not ({"fr", "front"} & legs):
        return False, "missing_fr_for_right_limb_prompt"
    if asks_both_front and not asks_left_limb and not asks_right_limb:
        if "front" not in legs and not ({"fl", "fr"} <= legs):
            return False, "missing_front_for_both_paws_prompt"

    # 4. Explicit repetition / cycle count consistency
    for pat, expected_k in _EXPLICIT_COUNT_PATTERNS:
        if pat.search(low):
            if expected_k not in n_vals:
                # Allow e.g. `n=k-1` or `k` repeated commands if explicitly split across statements
                repeated_cmd_ok = any(meta["cmd_names"].count(c) == expected_k for c in set(meta["cmd_names"]))  # type: ignore[union-attr]
                if not repeated_cmd_ok:
                    return False, f"count_mismatch_expected_n_{expected_k}_got_{sorted(n_vals)}"

    # 5. Speed polarity consistency (`slow` vs `fast` vs unmarked natural mid-range)
    has_slow = bool(_SLOW_CUE_RE.search(low))
    has_fast = bool(_FAST_CUE_RE.search(low))
    min_act = float(meta["min_active_spd"])  # type: ignore[arg-type]
    max_act = float(meta["max_active_spd"])  # type: ignore[arg-type]

    if has_slow and not has_fast:
        if min_act > 42.0 or max_act > 76.0:
            return False, f"slow_prompt_has_high_spd_{min_act}_{max_act}"
    elif has_fast and not has_slow:
        if max_act < 82.0:
            return False, f"fast_prompt_has_low_spd_{max_act}"
    elif has_slow and has_fast:
        if max_act < 78.0 or min_act > 44.0:
            return False, f"contrast_prompt_lacks_speed_spread_{min_act}_{max_act}"
    elif strict_unmarked_speed:
        if min_act < 48.0 or max_act > 85.0:
            return False, f"unmarked_natural_prompt_used_extreme_spd_{min_act}_{max_act}"

    return True, "ok"


SMOKE_CHOREOGRAPHIES: list[dict] = [
    {
        "id": "biscuits_and_tea_stand",
        "stance": "stand",
        "preserve_stance": True,
        "request": "pretend like you are making biscuits and tea",
        "dsl": (
            "face happy\n"
            "knead amp=18 n=3 hz=1.6 spd=72\n"
            "face curious\n"
            "stir fr x=26 y=-8 z=34 r=10 pitch=-4 n=3 hz=1.5 spd=72\n"
            "paw fr x=18 y=4 z=46 pitch=9 dz=4 spd=65\n"
            "hold 0.35\n"
            "face love\n"
            "lean pitch=0 dz=0 spd=68"
        ),
    },
    {
        "id": "biscuits_and_tea_sit",
        "stance": "sit",
        "preserve_stance": True,
        "request": "pretend like you are making biscuits and tea",
        "dsl": (
            "face happy\n"
            "knead amp=16 n=3 hz=1.5 spd=70\n"
            "face curious\n"
            "stir fr x=24 y=-6 z=34 r=9 pitch=-3 n=3 hz=1.5 spd=70\n"
            "paw fr x=16 y=4 z=44 pitch=8 dz=3 spd=65\n"
            "hold 0.35\n"
            "face love\n"
            "lean pitch=0 dz=0 spd=65"
        ),
    },
    {
        "id": "stalk_like_a_cat_crouch",
        "stance": "crouch",
        "preserve_stance": True,
        "request": "stalk like a cat",
        "dsl": (
            "face curious\n"
            "crouch dz=-4 wid=8 spd=62 via\n"
            "lean dx=-8 dy=-9 dz=-6 pitch=-4 yaw=-8 wid=8 spd=55 via\n"
            "paw fl x=32 z=8 pitch=-4 dz=-5 spd=55 via\n"
            "lean dx=10 dy=9 dz=-6 pitch=-5 yaw=8 wid=8 spd=55 via\n"
            "paw fr x=32 z=8 pitch=-4 dz=-5 spd=55 via\n"
            "lean dx=0 dz=-2 pitch=-2 yaw=0 wid=8 spd=58"
        ),
    },
    {
        "id": "ancient_demon_kanzigeroth_stomp_roar",
        "stance": "stand",
        "preserve_stance": True,
        "request": "stomp fiercely like an ancient demon",
        "dsl": (
            "face angry\n"
            "lean dz=-24 pitch=-11 wid=14 spd=82 via\n"
            "lean dz=12 pitch=14 wid=14 spd=90\n"
            "stomp fl z=38 n=2 hz=2.0 spd=90\n"
            "stomp fr z=38 n=2 hz=2.0 spd=90\n"
            "face surprised_motion\n"
            "arch amp=22 spd=85 via\n"
            "lean dz=13 pitch=16 wid=12 spd=86\n"
            "hold 0.35\n"
            "lean dz=0 pitch=0 wid=0 spd=72"
        ),
    },
    {
        "id": "shy_peek_around_stand",
        "stance": "stand",
        "preserve_stance": True,
        "request": "act shy and peek around nervously",
        "dsl": (
            "face sad_motion\n"
            "lean dx=-14 dz=-20 pitch=-9 wid=-6 spd=65 via\n"
            "lean dx=-10 dy=10 dz=-16 yaw=15 roll=-8 pitch=3 wid=-4 spd=55 via\n"
            "lean dx=-10 dy=-10 dz=-16 yaw=-15 roll=8 pitch=3 wid=-4 spd=55\n"
            "face curious\n"
            "groove shiver amp=4 n=3 hz=3.2 spd=70\n"
            "lean dz=0 yaw=0 roll=0 pitch=0 wid=0 spd=65"
        ),
    },
    {
        "id": "high_formal_salute_sit",
        "stance": "sit",
        "preserve_stance": True,
        "request": "give a crisp formal right-paw salute from your seat",
        "dsl": (
            "face number_one\n"
            "paw fr x=28 y=-4 z=88 pitch=8 spd=78\n"
            "hold 0.55\n"
            "face happy\n"
            "lean pitch=0 spd=66"
        ),
    },
    {
        "id": "cow_eating_grass_sit",
        "stance": "sit",
        "preserve_stance": True,
        "request": "act like a calm cow slowly eating grass",
        "dsl": (
            "face happy\n"
            "lean dx=18 pitch=-19 dz=-8 yaw=8 spd=36 via\n"
            "lean dx=18 pitch=-18 dz=-7 yaw=-8 spd=34 via\n"
            "lean dx=12 pitch=-14 dz=-4 yaw=0 spd=36\n"
            "groove nod amp=5 n=3 hz=1.2 spd=36\n"
            "lean dx=0 pitch=0 dz=0 yaw=0 spd=58"
        ),
    },
    {
        "id": "sleepy_prone_sigh",
        "stance": "prone",
        "preserve_stance": True,
        "request": "let out a sleepy contented sigh while lying flat",
        "dsl": (
            "face sleepy\n"
            "lean dz=6 pitch=5 roll=-4 spd=30\n"
            "groove breathe amp=8 n=2 hz=0.55 spd=28\n"
            "lean dz=0 pitch=0 roll=0 spd=28"
        ),
    },
    {
        "id": "dmv_stomp_shrug_turn",
        "stance": "stand",
        "preserve_stance": True,
        "request": "stomp your right paw twice firmly, shrug, and turn away",
        "dsl": (
            "face bored\n"
            "stomp fr amp=28 n=2 hz=2.0 spd=78\n"
            "face shrug\n"
            "shrug front amp=18 n=1 spd=72\n"
            "step turn_r deg=60 spd=74\n"
            "lean yaw=0 pitch=0 spd=68"
        ),
    },
    {
        "id": "butter_churn_brow_wipe",
        "stance": "stand",
        "preserve_stance": True,
        "request": "churn butter vigorously three times then slowly wipe the sweat off your brow",
        "dsl": (
            "face excited\n"
            "paw fr x=30 y=-8 z=46 ox=4 oy=4 oz=18 n=3 hz=2.1 phase=sync spd=88\n"
            "face sleepy\n"
            "paw fl x=26 y=18 z=62 pitch=5 roll=-5 spd=68 via\n"
            "paw fl x=28 y=0 z=84 pitch=6 roll=0 spd=44 via\n"
            "paw fl x=30 y=-18 z=60 pitch=4 roll=5 spd=30\n"
            "hold 0.3\n"
            "lean pitch=0 roll=0 spd=60"
        ),
    },
]


# ---------------------------------------------------------------------------
# Held-Out 60-Prompt Novel & Real-Audit Failure Benchmark (`eval_novel_60.jsonl`)
# ---------------------------------------------------------------------------

EVAL_NOVEL_60_SUITE: list[dict[str, object]] = [
    # --- 1..10: Verbatim failed real SQLite prompts from the Dec 22 audit ---
    {
        "id": "audit_01_salute_left",
        "category": "audit_sqlite_failure",
        "stance": "stand",
        "preserve_stance": True,
        "request": "Raise left front paw high in the air as a formal salute gesture",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["paw"], ["wave"]], "required_legs": ["fl"], "speed_polarity": "any"},
    },
    {
        "id": "audit_02_salute_right",
        "category": "audit_sqlite_failure",
        "stance": "stand",
        "preserve_stance": True,
        "request": "Raise right front paw high in the air as a triumphant salute gesture",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["paw"], ["wave"]], "required_legs": ["fr"], "speed_polarity": "any"},
    },
    {
        "id": "audit_03_wave_both_3_stomps",
        "category": "audit_sqlite_failure",
        "stance": "stand",
        "preserve_stance": True,
        "request": "Wave both front paws side to side high in the air like excited arms, then bring one paw down hard three times as a dramatic fist stomp on the floor",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["wave", "stomp"], "expected_count_n": 3, "speed_polarity": "fast"},
    },
    {
        "id": "audit_04_teapot_4beat_pour_sip",
        "category": "audit_sqlite_failure",
        "stance": "stand",
        "preserve_stance": True,
        "request": "Pretend to pick up a teapot with front paws, lift it over an imaginary cup, tilt to pour tea, then set it down and raise head to sip from the cup",
        "assertions": {"min_clauses": 2, "any_of_cmds": [["paw"], ["stir"], ["lean"]], "speed_polarity": "any"},
    },
    {
        "id": "audit_05_dmv_2_stomps_shrug_turn",
        "category": "audit_sqlite_failure",
        "stance": "stand",
        "preserve_stance": True,
        "request": "Stomp front right paw on the floor twice like an impatient DMV clerk, then shrug and turn slightly toward the audience",
        "assertions": {"min_clauses": 3, "all_of_cmds": ["stomp", "shrug"], "required_legs": ["fr"], "expected_count_n": 2, "speed_polarity": "any"},
    },
    {
        "id": "audit_06_dmv_head_tilt_paw_nod",
        "category": "audit_sqlite_failure",
        "stance": "stand",
        "preserve_stance": True,
        "request": "Do a dramatic head tilt with front paw raised like a polite DMV clerk gesturing to the next customer, then nod",
        "assertions": {"min_clauses": 2, "any_of_cmds": [["paw"], ["wave"]], "require_nod": True, "speed_polarity": "any"},
    },
    {
        "id": "audit_07_slow_dismissive_wave_both",
        "category": "audit_sqlite_failure",
        "stance": "stand",
        "preserve_stance": True,
        "request": "slow dismissive wave of both front paws, like brushing papers aside",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["wave"], ["paw"]], "speed_polarity": "slow"},
    },
    {
        "id": "audit_08_slow_6_kneads",
        "category": "audit_sqlite_failure",
        "stance": "stand",
        "preserve_stance": True,
        "request": "Knead both front paws on the floor like making biscuits — slow alternating press left and right paw, about 6 kneads",
        "assertions": {"min_clauses": 1, "all_of_cmds": ["knead"], "expected_count_n": 6, "speed_polarity": "slow"},
    },
    {
        "id": "audit_09_steady_status_dmv",
        "category": "audit_sqlite_failure",
        "stance": "stand",
        "preserve_stance": True,
        "is_steady_hold": True,
        "request": "Righted myself after being tipped; now standing steady again, facing forward with head level and ready for next customer at the DMV counter.",
        "assertions": {"min_clauses": 1, "is_steady_hold": True, "speed_polarity": "steady"},
    },
    {
        "id": "audit_10_grumpy_dmv_sigh",
        "category": "audit_sqlite_failure",
        "stance": "stand",
        "preserve_stance": True,
        "request": "Grumpy DMV sigh: shoulders sag, head droops forward with a long heavy sigh",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["lean"], ["groove"], ["shrug"]], "speed_polarity": "any"},
    },
    # --- 11..20: Mandatory named novel pantomimes across stances ---
    {
        "id": "novel_11_cow_eating_grass_sit",
        "category": "animal_grazing",
        "stance": "sit",
        "preserve_stance": True,
        "request": "cow eating grass",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["lean"], ["bow"]], "speed_polarity": "any"},
    },
    {
        "id": "novel_12_cow_eating_grass_stand",
        "category": "animal_grazing",
        "stance": "stand",
        "preserve_stance": True,
        "request": "graze peacefully like a cow munching clover off the pasture floor",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["lean"], ["bow"]], "speed_polarity": "any"},
    },
    {
        "id": "novel_13_butter_then_wipe_brow_stand",
        "category": "kitchen_pantomime",
        "stance": "stand",
        "preserve_stance": True,
        "request": "make butter then wipe sweat off brow",
        "assertions": {"min_clauses": 2, "any_of_cmds": [["paw"], ["stir"]], "require_high_z": 58.0, "speed_polarity": "any"},
    },
    {
        "id": "novel_14_butter_then_wipe_brow_sit",
        "category": "kitchen_pantomime",
        "stance": "sit",
        "preserve_stance": True,
        "request": "churn butter hard from your seat, then slowly wipe the sweat across your forehead",
        "assertions": {"min_clauses": 2, "any_of_cmds": [["paw"], ["stir"]], "require_high_z": 58.0, "speed_polarity": "contrast"},
    },
    {
        "id": "novel_15_turn_left_right_back_3",
        "category": "hybrid_locomotion",
        "stance": "stand",
        "preserve_stance": True,
        "request": "turn left, then right, then walk backwards three steps",
        "assertions": {"min_clauses": 3, "all_of_cmds": ["step"], "expected_count_n": 3, "speed_polarity": "any"},
    },
    {
        "id": "novel_16_hybrid_turn_lean_back_bow",
        "category": "hybrid_locomotion",
        "stance": "stand",
        "preserve_stance": True,
        "request": "turn left 45 degrees, lean in curiously, back up three steps, then give a shy bow",
        "assertions": {"min_clauses": 4, "all_of_cmds": ["step", "lean", "bow"], "expected_count_n": 3, "speed_polarity": "any"},
    },
    {
        "id": "novel_17_sit_salute_high",
        "category": "formal_gesture",
        "stance": "sit",
        "preserve_stance": True,
        "request": "stay seated and snap your right front paw up into a crisp military salute",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["paw"]], "required_legs": ["fr"], "speed_polarity": "fast"},
    },
    {
        "id": "novel_18_hind_left_ear_scratch",
        "category": "canine_instinct",
        "stance": "stand",
        "preserve_stance": True,
        "request": "tilt your head and scratch an itchy ear four times with your back left leg",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["scratch"], "required_legs": ["rl"], "expected_count_n": 4, "speed_polarity": "any"},
    },
    {
        "id": "novel_19_hind_right_dirt_kick",
        "category": "canine_instinct",
        "stance": "stand",
        "preserve_stance": True,
        "request": "kick backward twice with your hind right leg like covering up a buried bone",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["paw"], ["scratch"], ["stomp"]], "required_legs": ["rr"], "expected_count_n": 2, "speed_polarity": "any"},
    },
    {
        "id": "novel_20_prone_sleepy_sigh",
        "category": "prone_micro",
        "stance": "prone",
        "preserve_stance": True,
        "request": "stay lying flat on your belly and let out a slow sleepy sigh",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["groove"], ["lean"]], "speed_polarity": "slow"},
    },
    # --- 21..40: Contrastive tempo, asymmetric shrugs, seated/crouched mimes & stance transitions ---
    {
        "id": "novel_21_prone_rabbit_dream",
        "category": "prone_micro",
        "stance": "prone",
        "preserve_stance": True,
        "request": "quiver gently while resting flat on the floor as if dreaming of chasing squirrels",
        "assertions": {"min_clauses": 1, "all_of_cmds": ["groove"], "speed_polarity": "slow"},
    },
    {
        "id": "novel_22_asymmetric_left_shrug",
        "category": "social_cue",
        "stance": "stand",
        "preserve_stance": True,
        "request": "give a sassy one-sided left shoulder shrug and cock your head",
        "assertions": {"min_clauses": 1, "all_of_cmds": ["shrug"], "required_legs": ["fl"], "speed_polarity": "any"},
    },
    {
        "id": "novel_23_asymmetric_right_shrug_sit",
        "category": "social_cue",
        "stance": "sit",
        "preserve_stance": True,
        "request": "from your seat, give a slow reluctant right shoulder shrug and shake your head",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["shrug"], "required_legs": ["fr"], "speed_polarity": "slow"},
    },
    {
        "id": "novel_24_startle_freeze_slow_peek",
        "category": "timing_contrast",
        "stance": "stand",
        "preserve_stance": True,
        "request": "jolt backward fast in sudden alarm, freeze dead still, then creep forward into a slow cautious peek",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["lean", "hold"], "speed_polarity": "contrast"},
    },
    {
        "id": "novel_25_crouch_ambush_pounce_step",
        "category": "feline_instinct",
        "stance": "crouch",
        "preserve_stance": False,
        "expected_target_stance": "stand",
        "request": "wiggle low in your crouch, creep forward two steps, then arch your back tall",
        "assertions": {"min_clauses": 3, "all_of_cmds": ["step", "arch"], "expected_count_n": 2, "speed_polarity": "any"},
    },
    {
        "id": "novel_26_crouch_laser_track",
        "category": "feline_instinct",
        "stance": "crouch",
        "preserve_stance": True,
        "request": "stay low in a crouch and track a laser dot slowly from left to right across the rug",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["lean"], ["crouch"]], "speed_polarity": "slow"},
    },
    {
        "id": "novel_27_wash_dishes_sit",
        "category": "kitchen_pantomime",
        "stance": "sit",
        "preserve_stance": True,
        "request": "pretend to scrub a dinner plate in circles with your right paw and shake off the soapsuds",
        "assertions": {"min_clauses": 2, "any_of_cmds": [["stir"], ["paw"]], "required_legs": ["fr"], "speed_polarity": "any"},
    },
    {
        "id": "novel_28_motorcycle_dodge",
        "category": "imaginative_mime",
        "stance": "stand",
        "preserve_stance": True,
        "request": "lean forward like riding a fast motorcycle, then swerve sharply left to dodge a flying ice cream cone",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["lean"], "speed_polarity": "fast"},
    },
    {
        "id": "novel_29_sun_visor_horizon_scan",
        "category": "3d_paw_via",
        "stance": "stand",
        "preserve_stance": True,
        "request": "shade your eyes from the bright sun with your left paw and scan the horizon left to right",
        "assertions": {"min_clauses": 1, "all_of_cmds": ["paw"], "required_legs": ["fl"], "require_high_z": 60.0, "speed_polarity": "any"},
    },
    {
        "id": "novel_30_cat_face_groom_sit",
        "category": "3d_paw_via",
        "stance": "sit",
        "preserve_stance": True,
        "request": "lick your right front paw and wipe it gently over your whiskers and ear like a tidy housecat",
        "assertions": {"min_clauses": 1, "all_of_cmds": ["paw"], "required_legs": ["fr"], "require_high_z": 58.0, "speed_polarity": "slow"},
    },
    {
        "id": "novel_31_hen_pecking_seeds_sit",
        "category": "animal_grazing",
        "stance": "sit",
        "preserve_stance": True,
        "request": "dip your snout down to peck grain off the floor three times like a hungry chicken",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["lean"], ["groove"]], "speed_polarity": "any"},
    },
    {
        "id": "novel_32_puppy_lapping_water_sit",
        "category": "animal_grazing",
        "stance": "sit",
        "preserve_stance": True,
        "request": "lean nose-down from your seat to lap cool water out of a bowl, then perk up refreshed",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["lean"], "speed_polarity": "any"},
    },
    {
        "id": "novel_33_fist_bump_celebrate",
        "category": "social_cue",
        "stance": "stand",
        "preserve_stance": True,
        "request": "hold your right paw out high for a fist bump, pause, then wag joyfully three times",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["paw", "groove"], "required_legs": ["fr"], "expected_count_n": 3, "speed_polarity": "any"},
    },
    {
        "id": "novel_34_hesitant_wave_vs_bold_1",
        "category": "contrastive_pair",
        "stance": "sit",
        "preserve_stance": True,
        "request": "give a timid, barely-lifted slow wave twice with your left paw",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["wave"], ["paw"]], "required_legs": ["fl"], "expected_count_n": 2, "speed_polarity": "slow"},
    },
    {
        "id": "novel_35_hesitant_wave_vs_bold_2",
        "category": "contrastive_pair",
        "stance": "sit",
        "preserve_stance": True,
        "request": "wave both front paws wildly four times with ecstatic energy!",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["wave"], ["paw"]], "required_legs": ["front"], "expected_count_n": 4, "speed_polarity": "fast"},
    },
    {
        "id": "novel_36_hesitant_stomp_vs_furious_1",
        "category": "contrastive_pair",
        "stance": "stand",
        "preserve_stance": True,
        "request": "tap your left front paw gently twice to politely ask for attention",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["tap"], ["stomp"]], "required_legs": ["fl"], "expected_count_n": 2, "speed_polarity": "slow"},
    },
    {
        "id": "novel_37_hesitant_stomp_vs_furious_2",
        "category": "contrastive_pair",
        "stance": "stand",
        "preserve_stance": True,
        "request": "slam your left front paw down furiously four times in a mini tantrum",
        "assertions": {"min_clauses": 1, "all_of_cmds": ["stomp"], "required_legs": ["fl"], "expected_count_n": 4, "speed_polarity": "fast"},
    },
    {
        "id": "novel_38_sit_down_shrug_nod",
        "category": "stance_transition",
        "stance": "stand",
        "preserve_stance": False,
        "expected_target_stance": "sit",
        "request": "take a seat, shrug both shoulders, and nod twice",
        "assertions": {"min_clauses": 3, "all_of_cmds": ["stance", "shrug"], "expected_count_n": 2, "speed_polarity": "any"},
    },
    {
        "id": "novel_39_lie_down_and_sigh",
        "category": "stance_transition",
        "stance": "stand",
        "preserve_stance": False,
        "expected_target_stance": "prone",
        "request": "settle flat onto your belly for a nap and breathe slowly",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["stance"], "speed_polarity": "slow"},
    },
    {
        "id": "novel_40_rise_from_prone_stretch",
        "category": "stance_transition",
        "stance": "prone",
        "preserve_stance": False,
        "expected_target_stance": "stand",
        "request": "wake up, stand back on your feet, and do a big morning stretch",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["stance", "stretch"], "speed_polarity": "any"},
    },
    # --- 41..60: Diverse 1..4-clause spatial, musical, workplace, creature & steady-narration tests ---
    {
        "id": "novel_41_steady_status_sit",
        "category": "steady_status",
        "stance": "sit",
        "preserve_stance": True,
        "is_steady_hold": True,
        "request": "Sitting quietly and listening attentively while Greg finishes explaining the plan.",
        "assertions": {"min_clauses": 1, "is_steady_hold": True, "speed_polarity": "steady"},
    },
    {
        "id": "novel_42_steady_status_crouch",
        "category": "steady_status",
        "stance": "crouch",
        "preserve_stance": True,
        "is_steady_hold": True,
        "request": "Holding a calm steady crouch on standby, watching the doorway without moving.",
        "assertions": {"min_clauses": 1, "is_steady_hold": True, "speed_polarity": "steady"},
    },
    {
        "id": "novel_43_sidestep_dodge_shrug",
        "category": "hybrid_locomotion",
        "stance": "stand",
        "preserve_stance": True,
        "request": "sidestep two steps to the left, shrug nonchalantly, then sidestep two steps right",
        "assertions": {"min_clauses": 3, "all_of_cmds": ["step", "shrug"], "expected_count_n": 2, "speed_polarity": "any"},
    },
    {
        "id": "novel_44_turn_90_salute",
        "category": "hybrid_locomotion",
        "stance": "stand",
        "preserve_stance": True,
        "request": "turn right 90 degrees to face the flag and hold a formal right-paw salute",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["step", "paw"], "required_legs": ["fr"], "speed_polarity": "any"},
    },
    {
        "id": "novel_45_bartender_cocktail_shake",
        "category": "workplace_mime",
        "stance": "stand",
        "preserve_stance": True,
        "request": "shake a cocktail mixer vigorously high in the air with your right paw, then bow with flair",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["bow"], "required_legs": ["fr"], "require_high_z": 55.0, "speed_polarity": "fast"},
    },
    {
        "id": "novel_46_librarian_shush_headshake",
        "category": "workplace_mime",
        "stance": "sit",
        "preserve_stance": True,
        "request": "raise one front paw up to your snout to shush a noisy room, then slowly shake your head",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["paw"], "require_high_z": 58.0, "speed_polarity": "slow"},
    },
    {
        "id": "novel_47_traffic_cop_stop_turn",
        "category": "workplace_mime",
        "stance": "stand",
        "preserve_stance": True,
        "request": "hold up a crisp stop palm with your left paw, turn 60 degrees right, and wave cars through",
        "assertions": {"min_clauses": 3, "all_of_cmds": ["paw", "step", "wave"], "speed_polarity": "any"},
    },
    {
        "id": "novel_48_prairie_dog_sentry_crouch",
        "category": "animal_instinct",
        "stance": "crouch",
        "preserve_stance": True,
        "request": "pop your head up alertly from your crouch, check left and right, then hunker back low",
        "assertions": {"min_clauses": 2, "any_of_cmds": [["lean"], ["crouch"]], "speed_polarity": "any"},
    },
    {
        "id": "novel_49_wolf_howl_moon",
        "category": "animal_instinct",
        "stance": "sit",
        "preserve_stance": True,
        "request": "tilt your snout high toward the full moon like a lone wolf howling slowly",
        "assertions": {"min_clauses": 1, "any_of_cmds": [["lean"], ["arch"]], "speed_polarity": "slow"},
    },
    {
        "id": "novel_50_crab_sidestep_groove",
        "category": "animal_instinct",
        "stance": "stand",
        "preserve_stance": True,
        "request": "scuttle sideways three steps left like a little beach crab and wiggle happily",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["step", "groove"], "expected_count_n": 3, "speed_polarity": "any"},
    },
    {
        "id": "novel_51_orchestra_waltz_vs_finale",
        "category": "musical_rhythm",
        "stance": "sit",
        "preserve_stance": True,
        "request": "conduct a gentle slow waltz with your right paw, then erupt into a fast triumphant bounce",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["groove"], "required_legs": ["fr"], "speed_polarity": "contrast"},
    },
    {
        "id": "novel_52_bongo_drummer_4_taps",
        "category": "musical_rhythm",
        "stance": "sit",
        "preserve_stance": True,
        "request": "drum four snappy bongo taps with both front paws and nod to the beat",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["tap"], "expected_count_n": 4, "speed_polarity": "fast"},
    },
    {
        "id": "novel_53_jazz_sway_3",
        "category": "musical_rhythm",
        "stance": "stand",
        "preserve_stance": True,
        "request": "sway smoothly side to side three times to a mellow jazz melody",
        "assertions": {"min_clauses": 1, "all_of_cmds": ["groove"], "expected_count_n": 3, "speed_polarity": "any"},
    },
    {
        "id": "novel_54_magic_potion_stir_recoil",
        "category": "imaginative_mime",
        "stance": "stand",
        "preserve_stance": True,
        "request": "stir a tall cauldron three times with your left paw, then jolt back fast when it pops!",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["stir", "lean"], "required_legs": ["fl"], "expected_count_n": 3, "speed_polarity": "fast"},
    },
    {
        "id": "novel_55_bowling_windup_celebrate",
        "category": "imaginative_mime",
        "stance": "stand",
        "preserve_stance": True,
        "request": "swing your right paw forward to roll a bowling ball, hold breath watching, then bounce in celebration",
        "assertions": {"min_clauses": 3, "all_of_cmds": ["paw", "hold", "groove"], "required_legs": ["fr"], "speed_polarity": "any"},
    },
    {
        "id": "novel_56_guilty_dog_ate_shoe",
        "category": "emotional_arc",
        "stance": "stand",
        "preserve_stance": True,
        "request": "cower low with a guilty head droop, peek up timidly, and give a tiny slow tail wag",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["lean", "groove"], "speed_polarity": "slow"},
    },
    {
        "id": "novel_57_proud_guard_patrol",
        "category": "hybrid_locomotion",
        "stance": "stand",
        "preserve_stance": True,
        "request": "march forward two steps, turn left 90 degrees, and stand tall at proud attention",
        "assertions": {"min_clauses": 3, "all_of_cmds": ["step", "lean"], "expected_count_n": 2, "speed_polarity": "any"},
    },
    {
        "id": "novel_58_hind_both_stretch_shake",
        "category": "canine_instinct",
        "stance": "stand",
        "preserve_stance": True,
        "request": "stretch your back left leg out behind you, then do a full-body happy wiggle",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["paw", "groove"], "required_legs": ["rl"], "speed_polarity": "any"},
    },
    {
        "id": "novel_59_crouch_to_sit_wave",
        "category": "stance_transition",
        "stance": "crouch",
        "preserve_stance": False,
        "expected_target_stance": "sit",
        "request": "shift from your crouch into a polite sit and wave twice with your right paw",
        "assertions": {"min_clauses": 2, "all_of_cmds": ["stance", "wave"], "required_legs": ["fr"], "expected_count_n": 2, "speed_polarity": "any"},
    },
    {
        "id": "novel_60_four_beat_bakery_chef",
        "category": "kitchen_pantomime",
        "stance": "sit",
        "preserve_stance": True,
        "request": "knead pastry dough four times, stir glaze in a bowl twice with your right paw, wipe your brow, and nod proudly",
        "assertions": {"min_clauses": 4, "all_of_cmds": ["knead", "stir", "paw"], "required_legs": ["fr"], "expected_count_n": 4, "speed_polarity": "any"},
    },
]


def evaluate_novel_benchmark_assertions(bench_item: dict, dsl_text: str, phys_eval: dict) -> dict[str, object]:
    """Evaluate automated structural, limb, count, speed & MuJoCo physics assertions on one `eval_novel_60` item."""
    rules = dict(bench_item.get("assertions") or {})
    if not phys_eval.get("passed", False):
        return {
            "semantic_pass": False,
            "full_pass": False,
            "failed_checks": [f"physics:{phys_eval.get('reject_reason', 'failed')}"],
        }
    meta = phys_eval.get("structural") or extract_dsl_structural_metadata(dsl_text, str(bench_item["stance"]))
    cmds = set(meta["cmd_names"])
    grooves = set(meta["groove_kinds"])
    legs = set(meta["legs_used"])
    n_vals = set(meta["n_values"])
    failed: list[str] = []

    if rules.get("is_steady_hold"):
        forbidden = {"knead", "stir", "stomp", "tap", "wave", "scratch", "step", "bow", "stretch", "arch"}
        if cmds & forbidden or (grooves - {"breathe", "nod"}):
            failed.append(f"steady_hold_unrequested_motion:{sorted(cmds | grooves)}")
    else:
        min_cl = int(rules.get("min_clauses", 1))
        if int(meta["motion_beats"]) < min_cl:
            failed.append(f"clauses:{meta['motion_beats']}<{min_cl}")

    for req_cmd in rules.get("all_of_cmds", ()):
        if req_cmd not in cmds:
            failed.append(f"missing_cmd:{req_cmd}")

    any_groups = rules.get("any_of_cmds")
    if any_groups:
        if not any(all(c in cmds for c in grp) for grp in any_groups):
            failed.append(f"missing_any_of:{any_groups}")

    if rules.get("require_nod"):
        if "nod" not in grooves and "lean" not in cmds:
            failed.append("missing_nod")

    for r_leg in rules.get("required_legs", ()):
        if r_leg == "front":
            if "front" not in legs and not ({"fl", "fr"} <= legs):
                failed.append("missing_leg:front")
        elif r_leg in ("fl", "fr"):
            if r_leg not in legs and "front" not in legs:
                failed.append(f"missing_leg:{r_leg}")
        else:
            if r_leg not in legs:
                failed.append(f"missing_leg:{r_leg}")

    if "expected_count_n" in rules:
        exp_n = int(rules["expected_count_n"])
        if exp_n not in n_vals and not any(meta["cmd_names"].count(c) >= exp_n for c in cmds):
            failed.append(f"count_n:{sorted(n_vals)}!={exp_n}")

    if "require_high_z" in rules:
        req_z = float(rules["require_high_z"])
        if max(float(phys_eval.get("max_paw_z_mm", 0.0)), float(meta["cmd_max_paw_z_mm"])) < req_z:
            failed.append(f"high_z:<{req_z}")

    pol = str(rules.get("speed_polarity", "any"))
    if pol == "slow" and float(meta["min_active_spd"]) > 48.0:
        failed.append(f"speed_not_slow:{meta['min_active_spd']}")
    elif pol == "fast" and float(meta["max_active_spd"]) < 78.0:
        failed.append(f"speed_not_fast:{meta['max_active_spd']}")
    elif pol == "contrast" and (float(meta["max_active_spd"]) - float(meta["min_active_spd"]) < 25.0):
        failed.append(f"speed_no_contrast:{meta['active_spd_values']}")

    sem_ok = len(failed) == 0
    return {
        "semantic_pass": sem_ok,
        "full_pass": bool(phys_eval["passed"]) and sem_ok,
        "failed_checks": failed,
    }


def _four_bar_qpos20_np(body, q43_rad_t) -> np.ndarray:
    """Compute exact 20-DOF four-bar closed qpos `[sh, ca, pickup, cr, rod]*4` without importing mjlab."""
    import torch
    from gateway.neural_gait.tensor_body import wrap

    q43 = q43_rad_t.to(dtype=torch.float64)
    q0 = torch.zeros((1, 4, 3), dtype=torch.float64, device=q43.device)
    dx0, dz0, bc0, bs0, *_ = body.seed(q0)
    px0 = body.C[0] + body.r * math.cos(body.t0)
    pz0 = body.C[1] + body.r * math.sin(body.t0)
    gamma0 = torch.atan2(dz0 + body.b * bs0 - pz0, dx0 + body.b * bc0 - px0)

    dx, dz, bc, bs, *_ = body.seed(q43)
    beta = torch.atan2(bs, bc)
    th = body.t0 + q43[..., 2]
    px = body.C[0] + body.r * torch.cos(th)
    pz = body.C[1] + body.r * torch.sin(th)
    gamma = torch.atan2(dz + body.b * bs - pz, dx + body.b * bc - px)
    pickup = wrap(beta - body.b0 - q43[..., 1])
    rod = wrap(gamma - gamma0 - q43[..., 2])
    q20 = torch.stack((q43[..., 0], q43[..., 1], pickup, q43[..., 2], rod), dim=-1)
    return q20.reshape(-1, 20)[0].detach().cpu().numpy()


class HeadlessMuJoCoOracle:
    """Headless CPU MuJoCo `v2_lab` (500 Hz MG90S torque-speed plant) + ESP32-P4 `I²t` + 12-DoF kinematics oracle."""

    def __init__(self, policy_path: Path = DEFAULT_ACTIVE_POLICY):
        from dataclasses import replace
        from gateway.neural_gait.environment import EnvironmentConfig, GaitEnvironment
        from experiments.freestyle.neural_pose.actor import NeuralPoseActor
        from experiments.freestyle.neural_pose.contract import POSE_FOOT_SCALE_MM

        _ensure_native_library()
        self.actor = NeuralPoseActor(policy_path)
        env_json = policy_path.parent / "environment.json"
        self.manifold = PoseManifold(env_json, device="cpu") if env_json.exists() else PoseManifold(device="cpu")
        self.fb = _fast_numpy_body(self.manifold.body)
        self.cfg = replace(
            EnvironmentConfig(**vars(self.manifold.env_config)),
            collision_profile="locomotion",
            balance_enabled=False,
            heading_feedback_enabled=False,
            control_hz=50,
            physics_hz=500,
            foot_action_scale_mm=list(POSE_FOOT_SCALE_MM),
            randomization=0.0,
        )
        self.sim = GaitEnvironment(self.cfg, include_assembly=True, include_visuals=False)
        self._torso_body_id = int(self.sim.model.body("torso").id)
        self._joint_qpos_adrs = [int(self.sim.model.jnt_qposadr[self.sim.model.joint(j).id]) for j in JOINTS]
        self._joint_dof_adrs = [int(self.sim.model.jnt_dofadr[self.sim.model.joint(j).id]) for j in JOINTS]
        self._act_ids = [int(self.sim.model.actuator(j).id) for j in JOINTS]
        self._joint_qpos_adrs_np = np.asarray(self._joint_qpos_adrs, dtype=np.intp)
        self._joint_dof_adrs_np = np.asarray(self._joint_dof_adrs, dtype=np.intp)
        self._act_ids_np = np.asarray(self._act_ids, dtype=np.intp)
        self._inv_spd_lim = 1.0 / math.radians(self.cfg.motor_no_load_speed_deg_s)
        self._tau_max = float(self.cfg.torque_nm)
        compile_freestyle_dsl("face stand\nlean yaw=0 spd=70", make_stance_observation("stand"), self.manifold)

    def _step_500hz_mg90s(self, ctrl_rad: np.ndarray) -> None:
        import mujoco

        act_ids = self._act_ids_np
        dof_adrs = self._joint_dof_adrs_np
        inv_spd = self._inv_spd_lim
        tau_max = self._tau_max
        frange = self.sim.model.actuator_forcerange
        qvel = self.sim.data.qvel
        self.sim.data.ctrl[act_ids] = ctrl_rad
        for _ in range(10):
            ratio = qvel[dof_adrs] * inv_spd
            frange[act_ids, 0] = -tau_max * np.clip(1.0 + ratio, 0.0, 1.0)
            frange[act_ids, 1] = tau_max * np.clip(1.0 - ratio, 0.0, 1.0)
            mujoco.mj_step(self.sim.model, self.sim.data)

    def _read_true_joints_deg(self) -> np.ndarray:
        return self.sim.data.qpos[self._joint_qpos_adrs_np] * (180.0 / math.pi)

    def _read_true_vels_deg_s(self) -> np.ndarray:
        return self.sim.data.qvel[self._joint_dof_adrs_np] * (180.0 / math.pi)

    def reset_to_stance(self, stance: str) -> None:
        import mujoco
        import torch

        self.sim.reset(seed=42)
        init_proj_deg, _ = self.manifold.project_angles_deg(list(STANCE_ANCHORS_DEG[stance]))
        q_rad_t = torch.tensor(init_proj_deg, dtype=torch.float64).reshape(1, 4, 3) * (math.pi / 180.0)
        q20 = _four_bar_qpos20_np(self.manifold.body, q_rad_t)

        legs = ("rear_left", "rear_right", "front_left", "front_right")
        axes5 = ("shoulder", "carrier", "pickup", "crank", "rod")
        idx20 = 0
        for leg in legs:
            for ax in axes5:
                jid = self.sim.model.joint(f"{leg}_{ax}").id
                self.sim.data.qpos[self.sim.model.jnt_qposadr[jid]] = float(q20[idx20])
                idx20 += 1

        pts, _ = self.manifold.body.forward(q_rad_t)
        lowest_z_m = float(pts[0, :, 2].min().item()) * 1e-3
        self.sim.data.qpos[0] = 0.0
        self.sim.data.qpos[1] = 0.0
        min_z_init = 0.036 if stance == "prone" else 0.052
        z_pad = 0.012 if stance == "prone" else 0.016
        self.sim.data.qpos[2] = max(min_z_init, -lowest_z_m + z_pad)
        if stance == "sit":
            half_p = math.radians(-15.0 * 0.5)
            self.sim.data.qpos[3:7] = [math.cos(half_p), 0.0, math.sin(half_p), 0.0]
        else:
            self.sim.data.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]
        self.sim.data.qvel[:] = 0.0
        mujoco.mj_forward(self.sim.model, self.sim.data)

        _, phys_rad = self.manifold.body.pwm(q_rad_t.reshape(1, 12))
        ctrl = phys_rad[0].numpy().copy()
        settle_steps = 15 if stance == "prone" else 12
        for _ in range(settle_steps):
            self._step_500hz_mg90s(ctrl)

    def _build_gait_surrogate_segment(self, gait_seg: dict) -> dict:
        """Build a closed-chain 50 Hz diagonal-trot stepping trajectory to stress-test `step` transitions in MuJoCo."""
        g_cmd = str(gait_seg.get("command", "walk_forward"))
        cycles = max(1, min(6, int(gait_seg.get("cycles", 2))))
        spd_pct = float(gait_seg.get("speed_pct", 70.0))
        spd_scale = max(0.30, min(1.0, spd_pct / 100.0))
        hz = max(1.3, min(2.4, 1.85 * (spd_pct / 70.0)))
        active_s = cycles / hz
        settle_s = 0.22
        total_s = active_s + settle_s
        dt_s = 0.02
        t_cnt = max(6, int(math.ceil(total_s / dt_s)) + 1)
        t = np.linspace(0.0, total_s, t_cnt, dtype=np.float64)
        act_mask = t <= active_s
        tau = np.clip(t, 0.0, active_s)
        env = np.where(act_mask, np.minimum(1.0, np.minimum(tau / 0.10, (active_s - tau) / 0.10)), 0.0)
        theta = 2.0 * math.pi * hz * tau

        feet_st = self.fb.origin
        desired = np.repeat(feet_st[None, :, :], t_cnt, axis=0)
        sup = np.ones((t_cnt, 4), dtype=np.float64)

        lift_a = np.maximum(0.0, np.sin(theta)) * 14.0 * env
        lift_b = np.maximum(0.0, -np.sin(theta)) * 14.0 * env
        swing = np.cos(theta) * env

        dx_amp, dy_amp, yaw_sign = 0.0, 0.0, 0.0
        if g_cmd == "walk_forward":
            dx_amp = 10.0
        elif g_cmd == "walk_backward":
            dx_amp = -10.0
        elif g_cmd == "sidestep_left":
            dy_amp = 8.0
        elif g_cmd == "sidestep_right":
            dy_amp = -8.0
        elif g_cmd == "turn_left":
            yaw_sign = 1.0
        elif g_cmd == "turn_right":
            yaw_sign = -1.0

        for li in range(4):
            is_a = li in (0, 3)
            lift = lift_a if is_a else lift_b
            sw = swing if is_a else -swing
            y_turn = yaw_sign * (7.5 if li >= 2 else -7.5)
            desired[:, li, 0] += dx_amp * sw
            desired[:, li, 1] += (dy_amp + y_turn) * sw
            desired[:, li, 2] += lift
            sup[lift > 1.5, li] = 0.0

        norm_act = np.clip((desired - self.fb.origin[None, ...]) / self.fb.scale[None, ...], -1.0, 1.0)
        q_rad = self.fb.continuous_decode_rad(norm_act.reshape(t_cnt, 12)).reshape(t_cnt, 4, 3)
        pts_c, _ = self.fb.forward(q_rad)
        frames_foot = np.clip((pts_c - self.fb.origin[None, ...]) / self.fb.scale[None, ...], -1.0, 1.0).reshape(t_cnt, 12)
        frames_deg = np.rad2deg(q_rad.reshape(t_cnt, 12))
        stand_deg, stand_foot = self.manifold.project_angles_deg(list(STAND_ANGLES_DEG))
        frames_deg[-1] = np.asarray(stand_deg, dtype=np.float64)
        frames_foot[-1] = np.asarray(stand_foot, dtype=np.float64)
        sup[-1] = 1.0
        return {
            "kind": "trajectory_goal",
            "frames_deg": frames_deg,
            "frames_foot_norm": frames_foot,
            "frames_support": sup,
            "dt_s": dt_s,
            "duration_s": float(total_s),
            "speed_scale": spd_scale,
            "end_deg": list(stand_deg),
            "end_foot_norm": list(stand_foot),
            "end_support": [1.0, 1.0, 1.0, 1.0],
            "settle_end": True,
        }

    def evaluate_dsl(self, item: dict) -> dict:
        import torch

        stance = str(item["stance"])
        dsl_text = str(item["dsl"])
        try:
            meta = extract_dsl_structural_metadata(dsl_text, initial_stance=stance)
        except Exception as exc:
            return {
                "id": item.get("id", "invalid"),
                "request": item.get("request", ""),
                "initial_stance": stance,
                "passed": False,
                "reject_reason": f"syntax_error: {exc}",
                "dsl": dsl_text,
            }

        if item.get("check_consistency", False):
            cons_ok, cons_reason = verify_text_dsl_consistency(
                str(item.get("request", "")),
                dsl_text,
                initial_stance=stance,
                is_steady_hold=bool(item.get("is_steady_hold", False)),
                strict_unmarked_speed=bool(item.get("strict_unmarked_speed", True)),
            )
            if not cons_ok:
                return {
                    "id": item.get("id", "invalid"),
                    "request": item.get("request", ""),
                    "initial_stance": stance,
                    "passed": False,
                    "reject_reason": f"consistency_error: {cons_reason}",
                    "dsl": dsl_text,
                }

        self.reset_to_stance(stance)

        meas0_deg = self._read_true_joints_deg()
        xmat0 = self.sim.data.xmat[self._torso_body_id].reshape(3, 3).copy()
        xpos0_mm = self.sim.data.xpos[self._torso_body_id].copy() * 1000.0
        torso_z0_mm = float(xpos0_mm[2])
        pitch0_deg = -math.degrees(math.asin(max(-1.0, min(1.0, -float(xmat0[2, 0])))))
        roll0_deg = math.degrees(math.atan2(float(xmat0[2, 1]), float(xmat0[2, 2])))
        pts0_body, _ = self.fb.forward(np.deg2rad(meas0_deg.reshape(1, 4, 3)))
        world_feet0_mm = xpos0_mm[None, :] + (pts0_body[0] @ xmat0.T)
        body_feet0_mm = pts0_body[0].copy()

        quat0 = self.sim.data.qpos[3:7].tolist()
        gyro0 = self.sim.data.sensor("gyro").data.tolist()
        accel0 = self.sim.data.sensor("accel").data.tolist()
        obs = {
            "model": "v2-12servo",
            "joints": {
                j: {
                    "model_deg": float(meas0_deg[i]),
                    "filtered_model_deg": float(meas0_deg[i]),
                    "commanded_model_deg": float(meas0_deg[i]),
                    "home_deg": STAND_ANGLES_DEG[i],
                    "velocity_deg_s": 0.0,
                    "feedback_usable": True,
                }
                for i, j in enumerate(JOINTS)
            },
            "imu": {
                "available": True,
                "fresh": True,
                "orientation_wxyz": quat0,
                "angular_rate_rad_s": gyro0,
                "acceleration_m_s2": accel0,
            },
        }

        compiled = None
        try:
            t_cpu0 = time.thread_time()
            t_wall0 = time.perf_counter()
            compiled = compile_freestyle_dsl(dsl_text, obs, self.manifold)
            compile_dsl_wall_ms = (time.perf_counter() - t_wall0) * 1000.0
            compile_dsl_ms = (time.thread_time() - t_cpu0) * 1000.0
            if compile_dsl_ms >= 2.0:
                # Re-verify once cleanly in case of OS thread preemption jitter
                t_cpu0 = time.thread_time()
                t_wall0 = time.perf_counter()
                compiled = compile_freestyle_dsl(dsl_text, obs, self.manifold)
                compile_dsl_wall_ms = min(compile_dsl_wall_ms, (time.perf_counter() - t_wall0) * 1000.0)
                compile_dsl_ms = min(compile_dsl_ms, (time.thread_time() - t_cpu0) * 1000.0)

            t1 = time.perf_counter()
            segments = compile_goal_segments(compiled["program"], obs, self.manifold)
            compile_seg_ms = (time.perf_counter() - t1) * 1000.0
        except Exception as exc:
            return {
                "id": item.get("id", "invalid"),
                "request": item.get("request", ""),
                "initial_stance": stance,
                "passed": False,
                "reject_reason": f"compile_error: {exc}",
                "dsl": dsl_text,
            }
        total_compile_ms = compile_dsl_ms + compile_seg_ms

        history = PoseObservationHistory()
        init_deg, prev_act = self.manifold.project_angles_deg(meas0_deg.tolist())
        cmd_q_t = torch.tensor(init_deg, dtype=torch.float64).reshape(1, 12) * (math.pi / 180.0)
        hold_state = (list(init_deg), list(prev_act), self.manifold.infer_leg_support(init_deg))

        thermal_load = np.zeros(12, dtype=np.float64)
        peak_thermal = 0.0
        min_up_z = 1.0
        min_torso_z_mm = torso_z0_mm
        max_torso_z_mm = torso_z0_mm
        min_pitch_deg = pitch0_deg
        max_pitch_deg = pitch0_deg
        min_roll_deg = roll0_deg
        max_roll_deg = roll0_deg
        prev_stance_yaw_deg = 0.0
        accum_step_yaw_deg = 0.0
        min_yaw_deg = 0.0
        max_yaw_deg = 0.0
        wheelbase_mm = max(
            80.0,
            float(0.5 * (body_feet0_mm[2, 0] + body_feet0_mm[3, 0]) - 0.5 * (body_feet0_mm[0, 0] + body_feet0_mm[1, 0])),
        )
        min_joints_deg = meas0_deg.copy()
        max_joints_deg = meas0_deg.copy()
        peak_world_foot_lift_mm = np.zeros(4, dtype=np.float64)
        peak_body_foot_dz_mm = np.zeros(4, dtype=np.float64)
        min_body_foot_y_mm = body_feet0_mm[:, 1].copy()
        max_body_foot_y_mm = body_feet0_mm[:, 1].copy()
        peak_joint_vel_deg_s = 0.0
        sum_mean_vel_deg_s = 0.0
        sum_active_vel_deg_s = 0.0
        fell = False
        self_collision = False
        gait_entry_ok = True
        min_carrier_cmd_deg = 999.0
        total_ticks = 0
        distinct_phases = 0

        for seg in segments:
            kind = seg["kind"]
            if kind == "face":
                continue
            distinct_phases += 1
            if kind == "gait":
                cur_st = classify_posture_stance(self._read_true_joints_deg().tolist())
                if cur_st != "stand":
                    gait_entry_ok = False
                exec_seg = self._build_gait_surrogate_segment(seg)
                exec_kind = "trajectory_goal"
                if seg.get("command") in ("turn_left", "turn_right"):
                    t_deg = float(seg["turn_deg"]) if seg.get("turn_deg") is not None else float(seg.get("cycles", 2)) * 25.0
                    signed_turn = t_deg if seg.get("command") == "turn_left" else -t_deg
                    accum_step_yaw_deg += signed_turn
                    min_yaw_deg = min(min_yaw_deg, accum_step_yaw_deg)
                    max_yaw_deg = max(max_yaw_deg, accum_step_yaw_deg)
            else:
                exec_seg = seg
                exec_kind = kind
                if kind == "trajectory_goal" and len(seg.get("actions", ())) > 1:
                    distinct_phases += len(seg["actions"]) - 1

            if exec_kind == "hold":
                dur_s = max(0.02, float(exec_seg["seconds"]))
            elif exec_kind == "trajectory_goal":
                dur_s = float(exec_seg["duration_s"]) + (0.28 if exec_seg.get("settle_end", True) else 0.0)
            else:
                dur_s = float(exec_seg["duration_s"])
            n_ticks = max(1, int(round(dur_s / 0.02)))
            for k in range(n_ticks):
                elapsed_s = k * 0.02
                g_deg, g_foot, sup, spd = sample_goal_segment_at(
                    exec_seg, elapsed_s, self.manifold, hold_state=hold_state
                )
                meas_deg = self._read_true_joints_deg()
                vel_deg_s = self._read_true_vels_deg_s()
                cmd_deg_prev = np.rad2deg(cmd_q_t[0].numpy())
                quat = self.sim.data.qpos[3:7].tolist()
                gyro = self.sim.data.sensor("gyro").data.tolist()
                accel = self.sim.data.sensor("accel").data.tolist()
                feat = assemble_pose_features(
                    measured_deg=meas_deg.tolist(),
                    commanded_deg=cmd_deg_prev.tolist(),
                    velocity_deg_s=vel_deg_s.tolist(),
                    usable_flags=[True] * 12,
                    orientation_wxyz=quat,
                    angular_rate_rad_s=gyro,
                    acceleration_m_s2=accel,
                    goal_joint_deg=g_deg,
                    goal_foot_norm=g_foot,
                    leg_support=sup,
                    speed_scale=spd,
                    previous_action=prev_act,
                )
                obs_vec = history.push_and_project(total_ticks * 0.02, feat)
                act_list, _ = self.actor.infer_feet_mm(obs_vec)
                cmd_q_t, prev_act, _ = self.manifold.step_host_command(act_list, cmd_q_t, speed_scale=spd)
                _, q_phys_next = self.manifold.body.pwm(cmd_q_t)
                self._step_500hz_mg90s(q_phys_next[0].numpy())
                total_ticks += 1

                meas_now = self._read_true_joints_deg()
                vel_now = self._read_true_vels_deg_s()
                shaft_vel_deg_s = (meas_now - meas_deg) / 0.02
                abs_vel = np.abs(shaft_vel_deg_s)
                peak_joint_vel_deg_s = max(peak_joint_vel_deg_s, float(np.amax(abs_vel)))
                sum_mean_vel_deg_s += float(np.mean(abs_vel))
                sum_active_vel_deg_s += float(np.amax(abs_vel))

                cmd_now = np.rad2deg(cmd_q_t[0].numpy())
                min_carrier_cmd_deg = min(min_carrier_cmd_deg, float(min(cmd_now[c] for c in (1, 4, 7, 10))))
                thermal_load = step_p4_i2t_thermal_load(thermal_load, cmd_now, meas_now, vel_now, dt_s=0.02)
                peak_thermal = max(peak_thermal, float(np.amax(thermal_load)))

                min_joints_deg = np.minimum(min_joints_deg, meas_now)
                max_joints_deg = np.maximum(max_joints_deg, meas_now)

                xmat = self.sim.data.xmat[self._torso_body_id].reshape(3, 3)
                xpos_mm = self.sim.data.xpos[self._torso_body_id] * 1000.0
                up_z = float(xmat[2, 2])
                min_up_z = min(min_up_z, up_z)
                if up_z < 0.40:
                    fell = True
                torso_z_mm = float(xpos_mm[2])
                min_torso_z_mm = min(min_torso_z_mm, torso_z_mm)
                max_torso_z_mm = max(max_torso_z_mm, torso_z_mm)

                pitch_deg = -math.degrees(math.asin(max(-1.0, min(1.0, -float(xmat[2, 0])))))
                roll_deg = math.degrees(math.atan2(float(xmat[2, 1]), float(xmat[2, 2])))
                min_pitch_deg = min(min_pitch_deg, pitch_deg)
                max_pitch_deg = max(max_pitch_deg, pitch_deg)
                min_roll_deg = min(min_roll_deg, roll_deg)
                max_roll_deg = max(max_roll_deg, roll_deg)

                pts_now, _ = self.fb.forward(np.deg2rad(meas_now.reshape(1, 4, 3)))
                dy_legs = pts_now[0, :, 1] - body_feet0_mm[:, 1]
                sup_f = [dy_legs[li] for li in (2, 3) if sup[li] >= 0.5]
                sup_r = [dy_legs[li] for li in (0, 1) if sup[li] >= 0.5]
                if sup_f and sup_r:
                    mean_f_dy = sum(sup_f) / len(sup_f)
                    mean_r_dy = sum(sup_r) / len(sup_r)
                    prev_stance_yaw_deg = -math.degrees(math.atan2(mean_f_dy - mean_r_dy, wheelbase_mm))
                cur_total_yaw = accum_step_yaw_deg + prev_stance_yaw_deg
                min_yaw_deg = min(min_yaw_deg, cur_total_yaw)
                max_yaw_deg = max(max_yaw_deg, cur_total_yaw)

                world_feet_now = xpos_mm[None, :] + (pts_now[0] @ xmat.T)
                peak_world_foot_lift_mm = np.maximum(peak_world_foot_lift_mm, world_feet_now[:, 2] - world_feet0_mm[:, 2])
                peak_body_foot_dz_mm = np.maximum(peak_body_foot_dz_mm, pts_now[0, :, 2] - body_feet0_mm[:, 2])
                min_body_foot_y_mm = np.minimum(min_body_foot_y_mm, pts_now[0, :, 1])
                max_body_foot_y_mm = np.maximum(max_body_foot_y_mm, pts_now[0, :, 1])

                for c_idx in range(int(self.sim.data.ncon)):
                    con = self.sim.data.contact[c_idx]
                    b1 = int(self.sim.model.geom_bodyid[int(con.geom1)])
                    b2 = int(self.sim.model.geom_bodyid[int(con.geom2)])
                    if b1 != 0 and b2 != 0 and b1 != b2:
                        self_collision = True

            if exec_kind in ("pose_goal", "trajectory_goal", "oscillate_goal"):
                end_d = exec_seg["goal_deg"] if exec_kind == "pose_goal" else exec_seg["end_deg"]
                _, end_f = self.manifold.project_angles_deg(end_d)
                hold_state = (list(end_d), list(end_f), self.manifold.infer_leg_support(end_d))

        final_meas_deg = self._read_true_joints_deg().tolist()
        final_stance = classify_posture_stance(final_meas_deg)
        expected_target = item.get("expected_target_stance")
        if item.get("preserve_stance", True):
            if meta["uses_step"] and stance != "stand":
                stance_ok = compiled["target_stance"] == "stand" and final_stance == "stand"
            else:
                stance_ok = compiled["target_stance"] == stance and final_stance == stance
        elif expected_target:
            stance_ok = compiled["target_stance"] == expected_target and final_stance == expected_target
        else:
            stance_ok = compiled["target_stance"] == final_stance
        stance_ok = stance_ok and gait_entry_ok

        carrier_floor_ok = min_carrier_cmd_deg >= -28.5
        passed = (
            (not fell)
            and (not self_collision)
            and carrier_floor_ok
            and (peak_thermal <= 0.20)
            and (compile_dsl_ms < 2.0)
            and stance_ok
        )
        reject_reason = None
        if not passed:
            if fell:
                reject_reason = "fell"
            elif self_collision:
                reject_reason = "self_collision"
            elif not carrier_floor_ok:
                reject_reason = "carrier_floor"
            elif peak_thermal > 0.20:
                reject_reason = "thermal_i2t"
            elif compile_dsl_ms >= 2.0:
                reject_reason = "compile_over_2ms"
            else:
                reject_reason = "stance_mismatch"

        joint_rom = max_joints_deg - min_joints_deg
        max_joint_delta_deg = float(np.amax(joint_rom))
        foot_lift_mm = np.maximum(peak_world_foot_lift_mm, peak_body_foot_dz_mm)
        y_spans_mm = max_body_foot_y_mm - min_body_foot_y_mm
        cross_mid_fl = max(0.0, float(body_feet0_mm[2, 1] - min_body_foot_y_mm[2]))
        cross_mid_fr = max(0.0, float(max_body_foot_y_mm[3] - body_feet0_mm[3, 1]))
        cross_midline_y_span_mm = float(max(y_spans_mm[2], y_spans_mm[3], cross_mid_fl + cross_mid_fr))
        rel_pitch_min = min_pitch_deg - pitch0_deg
        rel_pitch_max = max_pitch_deg - pitch0_deg
        dz_min_mm = min_torso_z_mm - torso_z0_mm
        dz_max_mm = max_torso_z_mm - torso_z0_mm
        mean_vel_deg_s = sum_mean_vel_deg_s / max(1, total_ticks)
        mean_active_vel_deg_s = sum_active_vel_deg_s / max(1, total_ticks)

        outer_tags: list[str] = []
        if float(np.amax(foot_lift_mm[2:4])) > 68.0 or (meta["cmd_max_paw_z_mm"] > 68.0 and float(np.amax(foot_lift_mm[2:4])) > 56.0):
            outer_tags.append("paw_z_gt_68")
        if stance == "sit" and (rel_pitch_min < -15.0 or meta["cmd_min_pitch_deg"] <= -15.0):
            outer_tags.append("seated_pitch_lt_neg15")
        if meta["min_active_spd"] <= 36.0 or meta["max_active_spd"] >= 86.0:
            outer_tags.append("extreme_spd")
        if meta["uses_multi_knot_paw_via"]:
            outer_tags.append("multi_knot_paw_via")
        if meta["uses_hind_leg"]:
            outer_tags.append("hind_leg_rl_rr")
        if meta["uses_shrug"]:
            outer_tags.append("shrug")
        if meta["uses_step"] and meta["non_step_motions"] >= 1:
            outer_tags.append("hybrid_step_gesture")

        return {
            "id": item["id"],
            "request": item["request"],
            "source": item.get("source", "compositional"),
            "category": item.get("category", "general"),
            "is_val_ood": bool(item.get("is_val_ood", False)),
            "triplet_id": item.get("triplet_id"),
            "style_tag": item.get("style_tag"),
            "is_steady_hold": bool(item.get("is_steady_hold", False)),
            "initial_stance": stance,
            "target_stance": compiled["target_stance"],
            "final_measured_stance": final_stance,
            "stance_preserved": stance_ok,
            "gait_entry_ok": gait_entry_ok,
            "compile_dsl_ms": round(compile_dsl_ms, 3),
            "compile_dsl_wall_ms": round(compile_dsl_wall_ms, 3),
            "compile_segments_ms": round(compile_seg_ms, 3),
            "total_compile_ms": round(total_compile_ms, 3),
            "duration_s": round(total_ticks * 0.02, 2),
            "distinct_motion_phases": max(1, distinct_phases),
            "dsl_tokens_approx": len(compiled["dsl"].replace("=", " ").split()),
            "dsl_chars": len(compiled["dsl"]),
            "fell": fell,
            "self_collision": self_collision,
            "carrier_floor_ok": carrier_floor_ok,
            "min_carrier_cmd_deg": round(min_carrier_cmd_deg, 2),
            "min_up_z": round(min_up_z, 3),
            "peak_i2t_thermal_load": round(peak_thermal, 4),
            "peak_foot_lift_z_mm": [round(float(v), 1) for v in foot_lift_mm],
            "max_paw_z_mm": round(float(np.amax(foot_lift_mm)), 1),
            "max_front_paw_z_mm": round(float(np.amax(foot_lift_mm[2:4])), 1),
            "max_hind_paw_z_mm": round(float(np.amax(foot_lift_mm[0:2])), 1),
            "cross_midline_y_span_mm": round(cross_midline_y_span_mm, 1),
            "torso_z_span_mm": round(max_torso_z_mm - min_torso_z_mm, 1),
            "torso_z_range_mm": [round(min_torso_z_mm, 1), round(max_torso_z_mm, 1)],
            "dz_range_mm": [round(dz_min_mm, 1), round(dz_max_mm, 1)],
            "pitch_span_deg": round(max_pitch_deg - min_pitch_deg, 1),
            "pitch_range_deg": [round(min_pitch_deg, 1), round(max_pitch_deg, 1)],
            "rel_pitch_range_deg": [round(rel_pitch_min, 1), round(rel_pitch_max, 1)],
            "roll_span_deg": round(max_roll_deg - min_roll_deg, 1),
            "roll_range_deg": [round(min_roll_deg, 1), round(max_roll_deg, 1)],
            "yaw_span_deg": round(max_yaw_deg - min_yaw_deg, 1),
            "yaw_range_deg": [round(min_yaw_deg, 1), round(max_yaw_deg, 1)],
            "peak_joint_vel_deg_s": round(peak_joint_vel_deg_s, 1),
            "mean_joint_vel_deg_s": round(mean_vel_deg_s, 1),
            "mean_active_joint_vel_deg_s": round(mean_active_vel_deg_s, 1),
            "max_joint_delta_deg": round(max_joint_delta_deg, 1),
            "joint_rom_span_deg": [round(float(v), 1) for v in joint_rom],
            "structural": meta,
            "outer_envelope_tags": outer_tags,
            "passed": passed,
            "reject_reason": reject_reason,
            "dsl": compiled["dsl"],
            "dsl_inline": dsl_to_inline(compiled["dsl"]),
        }


# ---------------------------------------------------------------------------
# Anti-Collapse Quality Verifiers (Joint-Space Dedup, Text Shingles, Triplets)
# ---------------------------------------------------------------------------


def _normalize_prompt_text(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", text.lower())
    return " ".join(cleaned.split())


def _prompt_shingles(text: str) -> frozenset[str]:
    norm = _normalize_prompt_text(text)
    words = norm.split()
    shingles: set[str] = set(words)
    for i in range(len(words) - 1):
        shingles.add(f"{words[i]}_{words[i + 1]}")
    for i in range(len(words) - 2):
        shingles.add(f"{words[i]}_{words[i + 1]}_{words[i + 2]}")
    return frozenset(shingles)


def kinematic_feature_vector(ev: dict) -> np.ndarray:
    """Normalized 16-D physical rollout kinematics vector for Euclidean joint-space deduplication."""
    fl = ev["peak_foot_lift_z_mm"]
    dz_r = ev["dz_range_mm"]
    rp_r = ev["rel_pitch_range_deg"]
    return np.array(
        [
            fl[0] / 60.0,
            fl[1] / 60.0,
            fl[2] / 85.0,
            fl[3] / 85.0,
            ev["cross_midline_y_span_mm"] / 35.0,
            rp_r[0] / 20.0,
            rp_r[1] / 20.0,
            ev["roll_span_deg"] / 24.0,
            ev["yaw_span_deg"] / 45.0,
            dz_r[0] / 30.0,
            dz_r[1] / 20.0,
            ev["peak_joint_vel_deg_s"] / 450.0,
            ev["mean_active_joint_vel_deg_s"] / 150.0,
            ev["duration_s"] / 6.0,
            ev["distinct_motion_phases"] / 6.0,
            ev["max_joint_delta_deg"] / 140.0,
        ],
        dtype=np.float64,
    )


def verify_contrastive_triplet_separation(evals: list[dict]) -> tuple[bool, str]:
    """Verify that compiled MuJoCo rollouts in a contrastive style triplet separate measurably in physics."""
    valid = [e for e in evals if e.get("passed")]
    if len(valid) < 2:
        return False, "fewer_than_2_physics_valid_members"
    for i in range(len(valid)):
        for j in range(i + 1, len(valid)):
            a, b = valid[i], valid[j]
            speed_sep = (
                abs(a["mean_active_joint_vel_deg_s"] - b["mean_active_joint_vel_deg_s"]) >= 12.0
                or abs(a["peak_joint_vel_deg_s"] - b["peak_joint_vel_deg_s"]) >= 32.0
                or abs(a["duration_s"] - b["duration_s"]) >= 0.40
                or abs(a["structural"]["mean_spd"] - b["structural"]["mean_spd"]) >= 16.0
            )
            amp_sep = (
                abs(a["max_joint_delta_deg"] - b["max_joint_delta_deg"]) >= 10.0
                or abs(a["max_paw_z_mm"] - b["max_paw_z_mm"]) >= 10.0
                or abs(a["yaw_span_deg"] - b["yaw_span_deg"]) >= 9.0
            )
            a_p_mid = 0.5 * (a["rel_pitch_range_deg"][0] + a["rel_pitch_range_deg"][1])
            b_p_mid = 0.5 * (b["rel_pitch_range_deg"][0] + b["rel_pitch_range_deg"][1])
            posture_sep = (
                abs(a_p_mid - b_p_mid) >= 4.2
                or abs(a["torso_z_span_mm"] - b["torso_z_span_mm"]) >= 5.0
                or abs(a["roll_span_deg"] - b["roll_span_deg"]) >= 4.5
                or a["target_stance"] != b["target_stance"]
            )
            if not (speed_sep or amp_sep or posture_sep):
                return False, f"pair_{i}_{j}_collapsed"
    return True, "ok"


class PilotQualityGate:
    """Fast indexed anti-collapse, consistency, anti-blandness, joint-space & text deduplication verifier."""

    def __init__(
        self,
        *,
        max_per_skeleton: int = 12,
        max_per_1clause_skeleton: int = 55,
        kin_dist_tol: float = 0.085,
        text_jaccard_max: float = 0.72,
        protected_benchmarks: list[dict] | None = None,
    ):
        self.max_per_skeleton = max_per_skeleton
        self.max_per_1clause_skeleton = max_per_1clause_skeleton
        self.kin_dist_tol = kin_dist_tol
        self.text_jaccard_max = text_jaccard_max
        self.seen_text_keys: set[tuple[str, str]] = set()
        # Inverted token index -> indices into `self.accepted_shingles[stance]` for O(1) shingle Jaccard checks at 15k scale
        self.accepted_shingles: dict[str, list[frozenset[str]]] = {"stand": [], "sit": [], "crouch": [], "prone": []}
        self.token_index: dict[str, dict[str, list[int]]] = {"stand": {}, "sit": {}, "crouch": {}, "prone": {}}
        self.accepted_kin_by_skel: dict[tuple[str, str], list[np.ndarray]] = {}
        self.skeleton_counts: dict[str, int] = {}
        self.steady_hold_count = 0
        self.protected_shingles: list[frozenset[str]] = []
        self.protected_norms: set[str] = set()
        for b_item in (protected_benchmarks or ()):
            r_txt = str(b_item.get("request", ""))
            if r_txt:
                self.protected_norms.add(_normalize_prompt_text(r_txt))
                self.protected_shingles.append(_prompt_shingles(r_txt))

        self.reject_counts: dict[str, int] = {
            "syntax_or_compile_error": 0,
            "consistency_mismatch": 0,
            "fell": 0,
            "self_collision": 0,
            "carrier_floor": 0,
            "thermal_i2t": 0,
            "compile_over_2ms": 0,
            "stance_mismatch": 0,
            "timid_blandness_lt_18deg": 0,
            "steady_hold_quota_or_excess_motion": 0,
            "triplet_separation_failed": 0,
            "skeleton_cap_exceeded": 0,
            "kinematic_near_duplicate": 0,
            "text_near_duplicate": 0,
            "benchmark_holdout_collision": 0,
        }

    def register_existing(self, row: dict) -> None:
        stance = str(row["stance"])
        req = str(row["request"])
        norm_req = _normalize_prompt_text(req)
        self.seen_text_keys.add((stance, norm_req))
        sh = _prompt_shingles(req)
        st_list = self.accepted_shingles.setdefault(stance, [])
        idx = len(st_list)
        st_list.append(sh)
        t_idx = self.token_index.setdefault(stance, {})
        for tok in sh:
            if "_" in tok:
                t_idx.setdefault(tok, []).append(idx)
        kin = row.get("kinematics") or {}
        skel = str(kin.get("skeleton") or "")
        if skel:
            self.skeleton_counts[skel] = self.skeleton_counts.get(skel, 0) + 1
        if row.get("is_steady_hold"):
            self.steady_hold_count += 1

    def try_accept(self, ev: dict, *, max_steady_holds: int = 380, strict_unmarked_speed: bool = True) -> tuple[bool, str]:
        if not ev.get("passed", False):
            reason = str(ev.get("reject_reason") or "stance_mismatch")
            if reason.startswith("consistency_error"):
                self.reject_counts["consistency_mismatch"] += 1
            elif reason.startswith(("syntax_error", "compile_error")):
                self.reject_counts["syntax_or_compile_error"] += 1
            elif reason in self.reject_counts:
                self.reject_counts[reason] += 1
            else:
                self.reject_counts["stance_mismatch"] += 1
            return False, reason

        is_steady = bool(ev.get("is_steady_hold", False))
        cons_ok, cons_reason = verify_text_dsl_consistency(
            str(ev["request"]),
            str(ev["dsl"]),
            initial_stance=str(ev["initial_stance"]),
            is_steady_hold=is_steady,
            strict_unmarked_speed=strict_unmarked_speed,
        )
        if not cons_ok:
            self.reject_counts["consistency_mismatch"] += 1
            return False, f"consistency:{cons_reason}"

        if is_steady:
            if self.steady_hold_count >= max_steady_holds or ev["max_joint_delta_deg"] > 17.5:
                self.reject_counts["steady_hold_quota_or_excess_motion"] += 1
                return False, "steady_hold_quota_or_excess_motion"
        else:
            min_rom = 10.0 if ev["initial_stance"] == "prone" else 18.0
            if ev["max_joint_delta_deg"] < min_rom:
                self.reject_counts["timid_blandness_lt_18deg"] += 1
                return False, "timid_blandness_lt_18deg"

        stance = str(ev["initial_stance"])
        norm_req = _normalize_prompt_text(str(ev["request"]))
        if norm_req in self.protected_norms:
            self.reject_counts["benchmark_holdout_collision"] += 1
            return False, "benchmark_holdout_collision"

        if (stance, norm_req) in self.seen_text_keys:
            self.reject_counts["text_near_duplicate"] += 1
            return False, "text_near_duplicate"

        sh = _prompt_shingles(str(ev["request"]))
        for b_sh in self.protected_shingles:
            if sh and b_sh:
                inter_b = len(sh & b_sh)
                if inter_b > 0 and (inter_b / len(sh | b_sh)) > 0.62:
                    self.reject_counts["benchmark_holdout_collision"] += 1
                    return False, "benchmark_holdout_collision"

        # Fast candidate retrieval via bigram/trigram inverted index
        st_list = self.accepted_shingles.setdefault(stance, [])
        t_idx = self.token_index.setdefault(stance, {})
        cand_indices: set[int] = set()
        for tok in sh:
            if "_" in tok and tok in t_idx:
                for p_i in t_idx[tok]:
                    cand_indices.add(p_i)
        for p_i in cand_indices:
            prev_sh = st_list[p_i]
            inter = len(sh & prev_sh)
            if inter > 0 and (inter / len(sh | prev_sh)) > self.text_jaccard_max:
                self.reject_counts["text_near_duplicate"] += 1
                return False, "text_near_duplicate"

        skel = str(ev["structural"]["skeleton"])
        cl_cnt = int(ev["structural"]["clause_count"])
        skel_cap = self.max_per_1clause_skeleton if cl_cnt == 1 else self.max_per_skeleton
        if not is_steady and self.skeleton_counts.get(skel, 0) >= skel_cap:
            self.reject_counts["skeleton_cap_exceeded"] += 1
            return False, "skeleton_cap_exceeded"

        kvec = kinematic_feature_vector(ev)
        skel_bucket = self.accepted_kin_by_skel.setdefault((stance, skel), [])
        eff_kin_tol = min(self.kin_dist_tol, 0.014) if stance == "prone" else (
            min(self.kin_dist_tol, 0.024) if cl_cnt == 1 else self.kin_dist_tol
        )
        if not is_steady:
            for prev_vec in skel_bucket:
                if float(np.linalg.norm(kvec - prev_vec)) < eff_kin_tol:
                    self.reject_counts["kinematic_near_duplicate"] += 1
                    return False, "kinematic_near_duplicate"

        self.seen_text_keys.add((stance, norm_req))
        new_i = len(st_list)
        st_list.append(sh)
        for tok in sh:
            if "_" in tok:
                t_idx.setdefault(tok, []).append(new_i)
        skel_bucket.append(kvec)
        self.skeleton_counts[skel] = self.skeleton_counts.get(skel, 0) + 1
        if is_steady:
            self.steady_hold_count += 1
        return True, "accepted"


# ---------------------------------------------------------------------------
# Track A — Locked Single-Draw Semantic Clause & Multi-Clause Compositional Builder
# ---------------------------------------------------------------------------

_COUNT_WORDS = {
    1: "once",
    2: "twice",
    3: "three times",
    4: "four times",
    5: "five times",
    6: "six times",
    7: "seven times",
    8: "eight times",
}


@dataclass(frozen=True)
class SemanticClause:
    category: str
    text: str
    dsl: str
    speed_mode: str  # "natural" | "slow" | "fast"


def _pick_speed_for_mode(rng: random.Random, speed_mode: str, *, prone: bool = False) -> tuple[int, str]:
    """Return `(spd, adverb_prefix_or_empty)` strictly obeying the 60% natural / 40% extreme polarity rule."""
    if speed_mode == "slow":
        spd = rng.choice([22, 24, 26, 28, 30, 32, 34])
        adv = rng.choice(["slowly", "gently", "hesitantly", "sleepily", "cautiously", "lazily", "delicately"])
        return spd, adv
    if speed_mode == "fast" and not prone:
        spd = rng.choice([86, 88, 90, 92, 94, 96])
        adv = rng.choice(["snappily", "vigorously", "energetically", "frantically", "rapidly", "briskly", "sharply"])
        return spd, adv
    spd = rng.choice([54, 58, 62] if prone else [60, 64, 68, 70, 72, 74, 76, 78])
    return spd, ""


def _build_locked_clauses(rng: random.Random, stance: str, speed_mode: str) -> list[SemanticClause]:
    """Build atomic `SemanticClause` blocks where text, verb, leg, count, face & speed come from ONE locked draw."""
    out: list[SemanticClause] = []
    is_prone = stance == "prone"
    spd, adv = _pick_speed_for_mode(rng, speed_mode, prone=is_prone)
    adv_sp = f"{adv} " if adv else ""
    adv_tail = f" {adv}" if adv else ""

    fl_fr = rng.choice(["fl", "fr"])
    side_w = "left" if fl_fr == "fl" else "right"
    hind_l = rng.choice(["rl", "rr"])
    hind_w = "hind left" if hind_l == "rl" else "hind right"

    if is_prone:
        # Rich prone micro-motions that stay cleanly in `prone` without forcing rise to `crouch`
        n_br = rng.choice([2, 3, 4])
        n_shv = rng.choice([2, 3, 4])
        n_nd = rng.choice([2, 3])
        p_mode = "slow" if speed_mode == "slow" else "natural"
        p_spd = spd if speed_mode == "slow" else rng.choice([50, 54, 58, 62])
        p_adv = f"{adv} " if speed_mode == "slow" else ""
        sigh_txt = rng.choice([
            f"{p_adv}breathe out {_COUNT_WORDS[n_br]} while resting flat on your belly",
            f"{p_adv}take {_COUNT_WORDS[n_br]} deep belly breaths on the floor",
            f"{p_adv}exhale {_COUNT_WORDS[n_br]} in a peaceful floor rest",
            f"{p_adv}let your chest rise and fall {_COUNT_WORDS[n_br]} while lying flat",
        ])
        glance_txt = rng.choice([
            f"{p_adv}peek toward the {side_w} from your belly without getting up",
            f"{p_adv}angle your snout {side_w} to watch across the floor while staying flat",
            f"{p_adv}glance {side_w} from your belly rest without rising",
            f"{p_adv}cock your gaze {side_w} while stretched flat on the rug",
        ])
        shiver_txt = rng.choice([
            f"{p_adv}shiver {_COUNT_WORDS[n_shv]} in a cozy nap dream",
            f"{p_adv}quiver {_COUNT_WORDS[n_shv]} while dreaming flat on your belly",
            f"{p_adv}tremble {_COUNT_WORDS[n_shv]} on the floor as if chasing dream rabbits",
            f"{p_adv}shiver {_COUNT_WORDS[n_shv]} from a cool floor draft without getting up",
        ])
        nod_txt = rng.choice([
            f"{p_adv}nod {_COUNT_WORDS[n_nd]} from the floor without rising",
            f"{p_adv}bob your snout {_COUNT_WORDS[n_nd]} in agreement while lying flat",
            f"{p_adv}give a floor-level nod {_COUNT_WORDS[n_nd]} without lifting off your belly",
        ])
        scan_txt = rng.choice([
            f"{p_adv}sweep your gaze left and right across the floor while lying flat",
            f"{p_adv}watch an imaginary bug crawl from left to right from your belly",
            f"{p_adv}look left then right along the floorboards without rising",
        ])
        chin_txt = rng.choice([
            f"{p_adv}tilt your snout slightly upward toward the ceiling while lying flat",
            f"{p_adv}lift your chin a touch from your belly to gaze at the stars",
            f"{p_adv}perk your snout up slightly while staying flat on the floor",
        ])
        yaw_g = rng.choice([9, 11, 13]) * (1 if fl_fr == "fl" else -1)
        roll_g = rng.choice([-4, -6]) if fl_fr == "fl" else rng.choice([4, 6])
        out.extend(
            [
                SemanticClause(
                    "prone_sigh",
                    sigh_txt,
                    f"face sleepy\nlean dz={rng.choice([4, 6, 7])} pitch={rng.choice([3, 5])} spd={p_spd}\ngroove breathe amp={rng.choice([5, 7, 8, 9])} n={n_br} hz={rng.choice([0.5, 0.6, 0.7])} spd={p_spd}",
                    p_mode,
                ),
                SemanticClause(
                    f"prone_glance_{side_w}",
                    glance_txt,
                    f"face curious\nlean yaw={yaw_g} pitch={rng.choice([4, 6, 7])} roll={roll_g} dx={rng.choice([-4, 0, 5])} spd={p_spd}\nhold {rng.choice([0.3, 0.45, 0.6])}",
                    p_mode,
                ),
                SemanticClause(
                    "prone_shiver",
                    shiver_txt,
                    f"face love\ngroove shiver amp={rng.choice([4, 5, 6, 7])} n={n_shv} hz={rng.choice([2.4, 2.8, 3.1])} spd={p_spd}",
                    p_mode,
                ),
                SemanticClause(
                    "prone_nod",
                    nod_txt,
                    f"face nod\ngroove nod amp={rng.choice([5, 6, 8])} n={n_nd} hz={rng.choice([1.1, 1.3, 1.5])} spd={p_spd}",
                    p_mode,
                ),
                SemanticClause(
                    "prone_scan",
                    scan_txt,
                    f"face curious\nlean yaw=10 pitch=4 roll=-4 spd={p_spd} via\nlean yaw=-10 pitch=4 roll=4 spd={p_spd}",
                    p_mode,
                ),
                SemanticClause(
                    "prone_chin_up",
                    chin_txt,
                    f"face happy\nlean pitch={rng.choice([6, 8, 9])} dz={rng.choice([4, 6])} spd={p_spd}\nhold {rng.choice([0.35, 0.55])}",
                    p_mode,
                ),
            ]
        )
        return out

    # 1. All 8 Groove kinds — EACH strictly locked 1:1 to its own text, face, and count!
    g_choice = rng.choice(["wag", "wiggle", "bounce", "sway", "shiver", "breathe", "nod", "headshake"])
    n_g = rng.choice([2, 3, 4])
    cw_g = _COUNT_WORDS[n_g]
    if g_choice == "wag":
        g_txt = f"{adv_sp}wag your hips {cw_g}" if rng.random() < 0.5 else f"do a happy tail wag {cw_g}{adv_tail}"
        g_face, g_amp = "happy", rng.choice([12, 14, 16])
    elif g_choice == "wiggle":
        g_txt = f"{adv_sp}wiggle your whole body {cw_g}" if rng.random() < 0.5 else f"do a playful shimmy {cw_g}{adv_tail}"
        g_face, g_amp = "dance", rng.choice([9, 11, 13])
    elif g_choice == "bounce":
        g_txt = f"{adv_sp}bounce up and down {cw_g}" if rng.random() < 0.5 else f"hop-bounce in place {cw_g}{adv_tail}"
        g_face, g_amp = "celebrate", rng.choice([11, 13, 15])
    elif g_choice == "sway":
        g_txt = f"{adv_sp}sway side to side {cw_g}" if rng.random() < 0.5 else f"rock left and right {cw_g}{adv_tail}"
        g_face, g_amp = "love", rng.choice([10, 12, 14])
    elif g_choice == "shiver":
        g_txt = f"{adv_sp}shiver {cw_g} as if in a chilly breeze"
        g_face, g_amp = "surprised_motion", rng.choice([5, 6, 7])
    elif g_choice == "breathe":
        g_txt = f"{adv_sp}take deep breaths {cw_g} in place"
        g_face, g_amp = "sleepy", rng.choice([7, 9, 10])
    elif g_choice == "nod":
        g_txt = f"{adv_sp}nod your head {cw_g} in agreement"
        g_face, g_amp = "nod", rng.choice([8, 10, 12])
    else:
        g_txt = f"{adv_sp}shake your head {cw_g} in refusal"
        g_face, g_amp = "confused", rng.choice([11, 13, 15])
    out.append(SemanticClause(f"groove_{g_choice}", g_txt, f"face {g_face}\ngroove {g_choice} amp={g_amp} n={n_g} spd={spd}", speed_mode))

    # 2. Separate locked `bow`, `stretch`, and `arch` clauses (zero independent `rng.random()` mismatch!)
    amp_m = rng.choice([17, 20, 23])
    out.append(
        SemanticClause(
            "macro_bow",
            f"{adv_sp}{rng.choice(['dip into a polite bow', 'take a stage bow', 'drop into a puppy play bow'])}",
            f"face bow\nbow amp={amp_m} spd={spd}",
            speed_mode,
        )
    )
    out.append(
        SemanticClause(
            "macro_arch",
            f"{adv_sp}{rng.choice(['arch your spine tall', 'arch your back up proudly'])}",
            f"face surprised_motion\narch amp={amp_m} spd={spd}",
            speed_mode,
        )
    )
    if stance in ("stand", "sit"):
        out.append(
            SemanticClause(
                "macro_stretch",
                f"{adv_sp}{rng.choice(['extend your front legs in a big stretch', 'stretch out your front limbs'])}",
                f"face stretch\nstretch amp={amp_m} spd={spd}",
                speed_mode,
            )
        )

    # 3. High-Z Salute / Fist-Bump / Point (`z = 74..89 mm`)
    if stance in ("stand", "sit"):
        z_hi = rng.choice([76, 80, 84] if stance == "stand" else [78, 84, 89])
        out.append(
            SemanticClause(
                f"salute_{fl_fr}",
                f"{adv_sp}raise your {side_w} front paw high in a formal salute",
                f"face number_one\npaw {fl_fr} x=28 y={4 if fl_fr == 'fl' else -4} z={z_hi} pitch=7 spd={spd}\nhold 0.45",
                speed_mode,
            )
        )
        out.append(
            SemanticClause(
                f"fist_bump_{fl_fr}",
                f"{adv_sp}hold your {side_w} paw up high for a fist bump",
                f"face happy\npaw {fl_fr} x=38 y=0 z={z_hi - 4} pitch=6 spd={spd}\nhold 0.4",
                speed_mode,
            )
        )
        out.append(
            SemanticClause(
                f"point_{fl_fr}",
                f"{adv_sp}point overhead with your {side_w} front paw toward {rng.choice(['a firefly', 'a high shelf', 'a star'])}",
                f"face point\npaw {fl_fr} x=36 y={6 if fl_fr == 'fl' else -6} z={z_hi} pitch=9 dz=3 spd={spd}\nhold 0.35",
                speed_mode,
            )
        )

    # 4. Multi-knot 3D `paw ... via` trajectories (brow-wipe, sun-visor, whisker-wash, teapot-pour)
    if stance in ("stand", "sit"):
        z_ap = rng.choice([78, 82, 85] if stance == "stand" else [80, 85, 88])
        yo = 18 if fl_fr == "fl" else -18
        yi = -18 if fl_fr == "fl" else 18
        out.append(
            SemanticClause(
                f"brow_wipe_{fl_fr}",
                f"{adv_sp}wipe sweat across your brow with your {side_w} paw",
                (
                    f"face sleepy\n"
                    f"paw {fl_fr} x=26 y={yo} z=60 pitch=5 roll={-5 if fl_fr == 'fl' else 5} spd={spd} via\n"
                    f"paw {fl_fr} x=28 y=0 z={z_ap} pitch=6 roll=0 spd={spd} via\n"
                    f"paw {fl_fr} x=30 y={yi} z=58 pitch=4 roll={5 if fl_fr == 'fl' else -5} spd={spd}\n"
                    f"hold 0.25"
                ),
                speed_mode,
            )
        )
        out.append(
            SemanticClause(
                f"visor_scan_{fl_fr}",
                f"{adv_sp}shade your eyes with your {side_w} paw and scan across the horizon",
                (
                    f"face curious\n"
                    f"paw {fl_fr} x=28 y={yo // 2} z={z_ap - 2} yaw=11 pitch=6 spd={spd} via\n"
                    f"paw {fl_fr} x=28 y={yi // 2} z={z_ap - 2} yaw=-11 pitch=6 spd={spd}\n"
                    f"hold 0.3"
                ),
                speed_mode,
            )
        )
        out.append(
            SemanticClause(
                f"teapot_pour_{fl_fr}",
                f"{adv_sp}tip an imaginary teapot with your {side_w} paw to pour tea into a cup",
                (
                    f"face curious\n"
                    f"paw {fl_fr} x=32 y={yo} z=64 roll={-8 if fl_fr == 'fl' else 8} pitch=-3 spd={spd} via\n"
                    f"paw {fl_fr} x=34 y={yo // 3} z=50 roll={-14 if fl_fr == 'fl' else 14} pitch=-8 spd={spd}\n"
                    f"hold 0.25"
                ),
                speed_mode,
            )
        )

    # 5. Waves, Stomps, Taps, Kneads, Stirs
    w_leg = rng.choice([fl_fr, "front"])
    w_leg_txt = "both front paws" if w_leg == "front" else f"your {side_w} front paw"
    n_w = rng.choice([2, 3, 4])
    w_face = "bored" if speed_mode == "slow" else ("excited" if speed_mode == "fast" else "wave")
    w_adj = "dismissive " if speed_mode == "slow" else ("cheerful " if speed_mode == "natural" else "")
    out.append(
        SemanticClause(
            f"wave_{w_leg}",
            f"{adv_sp}give a {w_adj}wave {_COUNT_WORDS[n_w]} with {w_leg_txt}",
            f"face {w_face}\nwave {w_leg} amp={rng.choice([17, 20, 23])} n={n_w} spd={spd}",
            speed_mode,
        )
    )

    n_st = rng.choice([2, 3, 4])
    amp_st = rng.choice([18, 26, 34])
    out.append(
        SemanticClause(
            f"stomp_{fl_fr}",
            f"{adv_sp}stomp your {side_w} front paw {_COUNT_WORDS[n_st]}",
            f"face angry\nstomp {fl_fr} amp={amp_st} n={n_st} spd={spd}",
            speed_mode,
        )
    )

    n_tp = rng.choice([2, 3, 4])
    out.append(
        SemanticClause(
            f"tap_{fl_fr}",
            f"{adv_sp}tap your {side_w} paw {_COUNT_WORDS[n_tp]} on the floor",
            f"face thinking\ntap {fl_fr} amp={rng.choice([14, 22, 30])} n={n_tp} spd={spd}",
            speed_mode,
        )
    )

    n_kn = rng.choice([3, 4, 5, 6])
    out.append(
        SemanticClause(
            "knead_dough",
            f"{adv_sp}knead biscuit dough {_COUNT_WORDS[n_kn]} with both front paws",
            f"face {'sleepy' if speed_mode == 'slow' else 'love'}\nknead amp={rng.choice([15, 18, 21])} n={n_kn} spd={spd}",
            speed_mode,
        )
    )

    if stance in ("stand", "sit"):
        z_str = rng.choice([36, 54, 72])
        n_str = rng.choice([2, 3, 4])
        vessel = "floating potion cauldron" if z_str >= 64 else ("mixing bowl" if z_str >= 48 else "teacup")
        out.append(
            SemanticClause(
                f"stir_{fl_fr}",
                f"{adv_sp}stir a {vessel} {_COUNT_WORDS[n_str]} with your {side_w} paw",
                f"face curious\nstir {fl_fr} x=28 y={7 if fl_fr == 'fl' else -7} z={z_str} r={rng.choice([9, 12, 15])} n={n_str} spd={spd}",
                speed_mode,
            )
        )

    # 6. Shrugs (`fl`, `fr`, `front`)
    sh_leg = rng.choice(["fl", "fr", "front"])
    sh_txt = (
        "your left shoulder"
        if sh_leg == "fl"
        else ("your right shoulder" if sh_leg == "fr" else "both shoulders")
    )
    n_sh = rng.choice([1, 2])
    sh_cnt_txt = "" if n_sh == 1 else f" {_COUNT_WORDS[n_sh]}"
    out.append(
        SemanticClause(
            f"shrug_{sh_leg}",
            f"{adv_sp}shrug {sh_txt}{sh_cnt_txt}",
            f"face shrug\nshrug {sh_leg} amp={rng.choice([14, 18, 22])} n={n_sh} spd={spd}",
            speed_mode,
        )
    )

    # 7. Hind-leg `rl` / `rr` ear-scratch, dirt-kick & rear tap
    if stance in ("stand", "crouch"):
        n_sc = rng.choice([3, 4, 5])
        out.append(
            SemanticClause(
                f"hind_scratch_{hind_l}",
                f"{adv_sp}scratch behind your ear {_COUNT_WORDS[n_sc]} with your {hind_w} leg",
                (
                    f"face happy\n"
                    f"lean roll={7 if hind_l == 'rl' else -7} yaw={-8 if hind_l == 'rl' else 8} spd={spd}\n"
                    f"scratch {hind_l} x=24 z=24 amp=22 n={n_sc} spd={spd}"
                ),
                speed_mode,
            )
        )
        n_kk = rng.choice([2, 3])
        out.append(
            SemanticClause(
                f"hind_kick_{hind_l}",
                f"{adv_sp}kick backward {_COUNT_WORDS[n_kk]} with your {hind_w} leg",
                f"face excited\npaw {hind_l} x=-32 z=34 ox=14 oy=0 oz=10 n={n_kk} phase=sync spd={spd}",
                speed_mode,
            )
        )

    # 8. Seated grazing / drinking / pecking (`pitch <= -16 deg`)
    if stance == "sit":
        p_gr = rng.choice([-17, -18, -19, -20])
        dx_gr = rng.choice([15, 18, 22])
        graze_phrase = rng.choice([
            "dip your snout down to graze grass like a cow",
            "lean nose-down to drink water from a floor dish",
            "lower your snout to peck seeds off the floor",
        ])
        out.append(
            SemanticClause(
                "seated_graze",
                f"{adv_sp}{graze_phrase}",
                (
                    f"face happy\n"
                    f"lean dx={dx_gr} pitch={p_gr} dz=-7 yaw=8 spd={spd} via\n"
                    f"lean dx={dx_gr} pitch={p_gr + 1} dz=-6 yaw=-8 spd={spd}"
                ),
                speed_mode,
            )
        )

    # 9. Asymmetric 6-DoF gaze / head-tilt / prowl / recoil / peek
    yaw_l = rng.choice([14, 18, -14, -18])
    dir_l = "left" if yaw_l > 0 else "right"
    roll_l = rng.choice([-9, 9])
    out.append(
        SemanticClause(
            f"head_tilt_{dir_l}",
            f"{adv_sp}cock your head curiously toward the {dir_l}",
            f"face curious\nlean yaw={yaw_l} pitch=7 roll={roll_l} dz={2 if stance != 'crouch' else -2} spd={spd}\nhold 0.35",
            speed_mode,
        )
    )
    out.append(
        SemanticClause(
            "peek_both_ways",
            f"{adv_sp}peek left and right to survey the room",
            (
                f"face curious\n"
                f"lean yaw=16 pitch=3 roll=-6 dz={-6 if stance == 'stand' else -3} spd={spd} via\n"
                f"lean yaw=-16 pitch=3 roll=6 dz={-6 if stance == 'stand' else -3} spd={spd}"
            ),
            speed_mode,
        )
    )

    # 10. Bounded `step` locomotion (`fwd`, `back`, `left`, `right`, `turn_l`, `turn_r`)
    if stance == "stand":
        s_kind = rng.choice(["fwd", "back", "left", "right", "turn_l", "turn_r"])
        step_spd = max(32, spd)
        if s_kind in ("turn_l", "turn_r"):
            deg_v = rng.choice([30, 45, 60, 90])
            dir_t = "left" if s_kind == "turn_l" else "right"
            out.append(
                SemanticClause(
                    f"step_{s_kind}",
                    f"{adv_sp}turn {dir_t} {deg_v} degrees",
                    f"face curious\nstep {s_kind} deg={deg_v} spd={step_spd}",
                    speed_mode,
                )
            )
        else:
            n_s = rng.choice([2, 3, 4])
            dir_map = {"fwd": "walk forward", "back": "walk backward", "left": "sidestep left", "right": "sidestep right"}
            out.append(
                SemanticClause(
                    f"step_{s_kind}",
                    f"{adv_sp}{dir_map[s_kind]} {_COUNT_WORDS[n_s]}",
                    f"face walk\nstep {s_kind} n={n_s} spd={step_spd}",
                    speed_mode,
                )
            )

    return out


def is_held_out_compositional_pairing(categories: list[str]) -> bool:
    """Deterministically hold out ~8% of unseen multi-clause category pairings exclusively for `val.jsonl`."""
    if len(categories) < 2:
        return False
    base_pair = "::".join(sorted(c.split("_")[0] for c in categories[:2]))
    digest = int(hashlib.md5(base_pair.encode("utf-8")).hexdigest()[:8], 16)
    return (digest % 12) == 0


def sample_compositional_candidate(
    rng: random.Random,
    idx: int,
    *,
    target_stance: str | None = None,
    target_clauses: int | None = None,
    target_speed_mode: str | None = None,
    force_steady_hold: bool = False,
) -> dict:
    """Sample a 1..4-clause compositional candidate obeying exact production pyramid & speed polarity rules."""
    stance = target_stance or rng.choices(["stand", "sit", "crouch", "prone"], weights=[0.48, 0.25, 0.20, 0.07], k=1)[0]

    # ~2.5% calm steady-stance / status-narration prompts
    if force_steady_hold or (target_clauses in (None, 1) and target_speed_mode in (None, "natural") and (idx % 38 == 19)):
        dz_end = -2 if stance == "crouch" else 0
        prompts_by_st = {
            "stand": [
                "Standing steady and attentive, facing forward ready for the next request.",
                "Holding calm balanced standing posture on standby without fidgeting.",
                "Poised upright and listening quietly at my station.",
                "Remaining still and alert at the counter, waiting for the next customer.",
                "Back on all four feet, level-headed and calmly observing the room.",
            ],
            "sit": [
                "Sitting quietly and attentively while listening to instructions.",
                "Holding a calm composed seated posture without swaying.",
                "Seated steady and focused, waiting patiently for the next cue.",
                "Remaining poised in a quiet sit with gaze level ahead.",
            ],
            "crouch": [
                "Holding a steady alert crouch on standby without shifting.",
                "Staying low and completely still in a calm ready crouch.",
                "Crouched quietly and watching ahead with steady focus.",
            ],
            "prone": [
                "Resting flat and peaceful on standby without stirring.",
                "Lying calm and quiet on the floor, holding steady rest posture.",
                "Settled flat in a tranquil rest, completely relaxed and still.",
            ],
        }
        req_base = rng.choice(prompts_by_st[stance])
        context_tags = [
            "",
            " Ready whenever you are.",
            " Keeping head steady.",
            " Eyes forward and calm.",
            f" Check #{(idx % 97) + 1} nominal.",
        ]
        req = (req_base + rng.choice(context_tags)).strip()
        p_tiny = rng.choice([0, 2, 3])
        dsl = (
            f"face {'sleepy' if stance == 'prone' else 'listening'}\n"
            f"lean pitch={p_tiny} dz={dz_end} spd={rng.choice([36, 42, 48])}\n"
            f"hold {rng.choice([0.5, 0.7, 0.9])}"
        )
        return {
            "id": f"comp_{idx:06d}",
            "source": "compositional",
            "category": f"steady_status_{stance}",
            "is_steady_hold": True,
            "is_val_ood": (idx % 14 == 0),
            "stance": stance,
            "preserve_stance": True,
            "request": req,
            "dsl": validate_freestyle_dsl(dsl),
        }

    n_clauses = target_clauses or rng.choices([1, 2, 3, 4], weights=[0.25, 0.35, 0.25, 0.15], k=1)[0]
    speed_mode = target_speed_mode or rng.choices(
        ["natural", "slow", "fast", "contrast"],
        weights=[0.60, 0.18, 0.14, 0.08],
        k=1,
    )[0]
    if stance == "prone" and speed_mode in ("fast", "contrast"):
        speed_mode = "slow" if rng.random() < 0.5 else "natural"
    if n_clauses == 1 and speed_mode == "contrast":
        speed_mode = rng.choice(["slow", "fast"])

    # Dedicated explicit stance-transition choreography (~8% general, ~28% when waking/rising from `prone`)
    do_stance_tr = n_clauses in (2, 3) and speed_mode != "contrast" and (
        (idx % 13 == 4) or (stance == "prone" and (idx % 4 == 1))
    )
    if do_stance_tr:
        other_stances = [s for s in ("stand", "sit", "crouch", "prone") if s != stance]
        dest_st = rng.choices(
            other_stances,
            weights=[0.44 if s == "stand" else (0.28 if s == "sit" else (0.20 if s == "crouch" else 0.08)) for s in other_stances],
            k=1,
        )[0]
        spd_tr, adv_tr = _pick_speed_for_mode(rng, speed_mode, prone=(dest_st == "prone"))
        adv_tr_sp = f"{adv_tr} " if adv_tr else ""
        dest_cmd = rng.choice(["rest", "lay_down"]) if dest_st == "prone" else dest_st
        dest_verb = {
            "stand": rng.choice(["stand up upright", "rise to your feet", "get up into a stand"]),
            "sit": rng.choice(["sit down", "take a seat", "settle into a sit"]),
            "crouch": rng.choice(["drop into a crouch", "hunker down into a crouch", "sink into a low crouch"]),
            "prone": rng.choice(["lie flat on your belly", "settle all the way down flat"]),
        }[dest_st]
        follow_pool = _build_locked_clauses(rng, dest_st, speed_mode)
        rng.shuffle(follow_pool)
        follow = [c for c in follow_pool if not c.category.startswith("step_")][: n_clauses - 1]
        if follow:
            if len(follow) == 1:
                req = f"{adv_tr_sp}{dest_verb}, then {follow[0].text}"
            else:
                req = f"first {adv_tr_sp}{dest_verb}, next {follow[0].text}, and finally {follow[1].text}"
            dz_end = -2 if dest_st == "crouch" else 0
            rst_spd = min(68, max(30, spd_tr))
            dsl_lines = [f"face {dest_cmd if dest_cmd != 'prone' else 'rest'}", f"stance {dest_cmd} spd={spd_tr}"]
            dsl_lines.extend(c.dsl for c in follow)
            dsl_lines.append(f"lean dx=0 dy=0 dz={dz_end} yaw=0 pitch=0 roll=0 spd={rst_spd}")
            cats = [f"stance_{dest_st}"] + [c.category for c in follow]
            return {
                "id": f"comp_{idx:06d}",
                "source": "compositional",
                "category": "+".join(cats),
                "is_val_ood": is_held_out_compositional_pairing(cats),
                "stance": stance,
                "preserve_stance": False,
                "expected_target_stance": dest_st,
                "request": req,
                "dsl": validate_freestyle_dsl("\n".join(dsl_lines)),
            }

    # Build per-clause speed modes (supporting within-clip `contrast` fast <-> slow!)
    if speed_mode == "contrast" and n_clauses >= 2:
        first_fast = rng.random() < 0.6
        clause_modes = ["fast" if (k == 0) == first_fast else "slow" for k in range(n_clauses)]
    else:
        clause_modes = [speed_mode] * n_clauses

    chosen: list[SemanticClause] = []
    used_prefixes: set[str] = set()
    cur_st = stance
    preserve = True
    expected_target: str | None = None

    for k in range(n_clauses):
        c_mode = clause_modes[k]
        pool = _build_locked_clauses(rng, cur_st, c_mode)
        rng.shuffle(pool)
        picked: SemanticClause | None = None
        for cand in pool:
            pref = cand.category.split("_")[0]
            # Avoid conflicting limb/count assertions within the same multi-clause prompt
            if pref not in used_prefixes:
                picked = cand
                used_prefixes.add(pref)
                break
        if picked is None:
            picked = pool[0]
        chosen.append(picked)
        if picked.category.startswith("step_") and cur_st != "stand":
            cur_st = "stand"
            preserve = False
            expected_target = "stand"

    if len(chosen) == 1:
        req = chosen[0].text
    elif len(chosen) == 2:
        conn = rng.choice([", then ", ", and after that ", ", and next "])
        req = f"{chosen[0].text}{conn}{chosen[1].text}"
    elif len(chosen) == 3:
        if rng.random() < 0.5:
            req = f"first {chosen[0].text}, next {chosen[1].text}, and finally {chosen[2].text}"
        else:
            req = f"{chosen[0].text}, then {chosen[1].text}, then {chosen[2].text}"
    else:
        req = f"first {chosen[0].text}, then {chosen[1].text}, after that {chosen[2].text}, and finally {chosen[3].text}"

    # Conversational framing diversity (preserving exact speed/side/count polarity)
    lead_roll = rng.random()
    if lead_roll < 0.35:
        lead = rng.choice([
            "please ",
            "can you ",
            "go ahead and ",
            "for me, ",
            "right where you are, ",
            "show me how you ",
            "pretend to ",
        ])
        req = lead + req

    dz_reset = -2 if cur_st == "crouch" else 0
    end_mode = clause_modes[-1]
    reset_spd = 32 if end_mode == "slow" else (74 if end_mode == "fast" else (54 if cur_st == "prone" else 66))
    dsl_parts = [c.dsl for c in chosen]
    # Add clean stance-preserving neutral reset unless single macro/step already settles
    last_cat = chosen[-1].category
    if not last_cat.startswith(("step_", "macro_bow")):
        dsl_parts.append(f"lean dx=0 dy=0 dz={dz_reset} yaw=0 pitch=0 roll=0 spd={reset_spd}")

    cats = [c.category for c in chosen]
    item_out: dict[str, object] = {
        "id": f"comp_{idx:06d}",
        "source": "compositional",
        "category": "+".join(cats),
        "is_val_ood": is_held_out_compositional_pairing(cats),
        "stance": stance,
        "preserve_stance": preserve,
        "request": req,
        "dsl": validate_freestyle_dsl("\n".join(dsl_parts)),
    }
    if expected_target is not None:
        item_out["expected_target_stance"] = expected_target
    return item_out


# ---------------------------------------------------------------------------
# Track B — 120-Domain Morphology-Grounded Contrastive Teacher (`:8080/v1`)
# ---------------------------------------------------------------------------

TEACHER_TRAIN_DOMAINS: list[tuple[str, str, str]] = [
    # 105 training semantic domains across animals, kitchen, workplace, canine/feline, social, musical & spatial
    ("stand", "formal_salute", "military / naval officer salute with single front paw z=78..85 and proud posture"),
    ("sit", "cow_pasture_graze", "cow or calf grazing meadow clover nose-down pitch=-18..-20 dx=16..22 while seated"),
    ("stand", "butter_churn_brow", "pumping a wooden butter churn then wiping sweat across forehead with paw...via z=82"),
    ("sit", "teapot_ceremony", "tilting a teapot to pour tea, stirring cup, and lifting cup to snout z=82 to sip"),
    ("stand", "dmv_clerk_counter", "impatient DMV counter clerk stomping, shrugging, and pivoting away with step turn"),
    ("stand", "canine_ear_scratch", "dog tilting torso and scratching behind ear with hind leg rl or rr"),
    ("crouch", "tiger_jungle_stalk", "ambush predator stalking low in crouch with C1 via weight shifts and skimming paws"),
    ("sit", "symphony_conductor", "maestro conducting a tiny orchestra with front-paw baton arcs z=65..85"),
    ("prone", "sleepy_fireplace_nap", "resting flat in prone by a warm fire with breathing sighs and lazy glances"),
    ("stand", "doorbell_visitor", "reacting to an unexpected knock at the door with step + peek or welcome wave"),
    ("sit", "wizard_rune_spell", "tracing glowing magic runes in midair with stir z=70 and paw...via"),
    ("stand", "royal_throne_bow", "knight greeting royalty with step back, deep bow, and raised paw"),
    ("crouch", "bomb_tech_probe", "cautiously inspecting a mysterious ticking parcel on the floor from crouch"),
    ("sit", "marshmallow_campfire", "roasting a marshmallow on a stick over a campfire at z=65..80"),
    ("stand", "intersection_cop", "traffic officer holding high stop palm z=82, turning, and waving cars through"),
    ("stand", "truffle_hound_dig", "sniffing a scent trail left-right along the floor then digging with scratch"),
    ("sit", "dinner_table_beg", "puppy begging for cheese from dinner table with raised paws and head tilts"),
    ("stand", "standup_comedian", "stage comedian reacting to applause or awkward silence with bow, shrug, or step"),
    ("crouch", "low_limbo_ groove", "grooving and swaying underneath a low limbo bar in crouch"),
    ("stand", "sunrise_rooster_wake", "waking up at dawn with stretch, arch, and shake-off"),
    ("sit", "raindrop_window", "tracing raindrops down a windowpane from z=85 down to z=35 with paw...via"),
    ("stand", "foil_fencer", "fencing en-garde lunge step fwd and parry circles"),
    ("stand", "club_dj_mixer", "spinning vinyl on a DJ turntable with stir and dropping the bass bounce"),
    ("sit", "housecat_whisker_wash", "cat licking front paw and grooming over whiskers and ear via 3D arc"),
    ("stand", "penalty_kick_goalie", "soccer goalkeeper bracing wide wid=14 and diving high paw z=84"),
    ("prone", "sunny_porch_bask", "basking flat in a warm sunbeam in prone with blissful breaths and tiny nods"),
    ("stand", "laser_hallway_heist", "sneaking past museum security lasers with sidestep and deep lean"),
    ("sit", "crystal_ball_seer", "hovering paws around a fortune-teller crystal ball at z=68"),
    ("stand", "blacksmith_hammer", "forging steel on an anvil with high paw strikes and brow wipe"),
    ("stand", "circus_tightrope", "balancing step-by-step across a high wire with roll counterweights"),
    ("crouch", "meerkat_burrow_sentry", "prairie dog / meerkat scanning the sky for hawks from a crouch"),
    ("sit", "omakase_sushi_chef", "shaping sushi rice with knead and presenting dish forward"),
    ("stand", "opera_diva_aria", "hitting a dramatic high note with chest lift pitch=16 dz=11 and wide high paw"),
    ("stand", "ten_pin_bowler", "rolling a bowling ball smoothly and reacting to a strike or gutter"),
    ("sit", "quiet_librarian", "raising a paw to shush noisy patrons and shaking head"),
    ("stand", "castle_sentry_march", "marching patrol step fwd, turning crisp 90 deg, and saluting"),
    ("stand", "speakeasy_bartender", "shaking a cocktail shaker overhead z=78 and sliding glass"),
    ("sit", "chess_endgame", "pondering a tough chess board chin-low then making a decisive move"),
    ("stand", "bullfighter_cape", "sweeping a red matador cape with paw...via and sidestepping"),
    ("crouch", "bullfrog_fly_ambush", "frog crouching on a lilypad tracking a buzzing fly left and right"),
    ("sit", "soup_taster_chef", "stirring a pot of soup, lifting tasting spoon to snout, and nodding"),
    ("stand", "airport_marshaller", "guiding an airplane to the gate with dual front-paw signals z=75"),
    ("stand", "heavy_weightlifter", "bracing wide, straining to press an imaginary barbell high, and exhaling"),
    ("sit", "typist_coder", "tapping an imaginary keyboard rapidly or thoughtfully from a sit"),
    ("crouch", "crab_tidepool", "scuttling and swaying low like a hermit crab in a tidepool"),
    ("stand", "wedding_toast", "raising an imaginary champagne glass high z=82 and bowing warmly"),
    ("sit", "puppy_head_tilt_question", "listening to a squeaky toy sound with asymmetric yaw+roll head tilts"),
    ("stand", "donkey_back_kick", "flicking dirt or kicking backward with hind leg rl or rr"),
    ("prone", "hide_and_seek_flat", "hiding completely flat in prone and peeking one eye slightly left"),
    ("stand", "ice_hockey_slapshot", "winding up and sweeping a hockey stick across the floor then celebrating"),
    ("sit", "hen_grain_peck", "pecking seeds off the ground nose-down pitch=-18 from a sit"),
    ("stand", "umbrella_wind_gust", "holding onto an imaginary umbrella pulled upward and sideways by wind"),
    ("stand", "baseball_umpire", "calling a strike or safe out loud with dramatic paw punch or wide sweep"),
    ("sit", "meditation_monk", "breathing deeply in seated zen stillness and offering a serene bow"),
    ("crouch", "hedgehog_curl_shiver", "tucking small in a defensive crouch and shivering"),
    ("stand", "guitar_strummer", "strumming chords rhythmically with one front paw while bobbing head"),
    ("sit", "baby_bird_chirp", "tilting snout upward eagerly and fluttering front paws"),
    ("stand", "boxer_shadowbox", "weaving torso left-right and throwing crisp front-paw jabs"),
    ("stand", "royal_carpet_unroll", "rolling out a red carpet forward and stepping aside with a bow"),
    ("sit", "ice_cream_lick", "holding an imaginary ice cream cone at z=68 and nodding to lick it"),
    ("crouch", "fox_snow_listen", "fox cocking ears/head in crouch before diving nose-first into snow"),
    ("stand", " marching_band_drum_major", "leading a parade with high baton twirl and crisp steps"),
    ("prone", "starry_night_gaze_flat", "lying flat on belly looking slightly up pitch=8 at shooting stars"),
    ("stand", "sneezing_fit", "building up three suspenseful inhale leans then exploding in a sneeze shake"),
    ("sit", "fortune_cookie_crack", "cracking open a fortune cookie with both paws and reading curiously"),
    ("stand", "gardener_watering_can", "tilting a watering can left to right over flowers with paw...via"),
    ("stand", "hotel_concierge", "welcoming guests with a warm wave and gesturing right toward the elevator"),
    ("sit", "bongo_percussionist", "drumming rhythmic patterns on twin bongos from a sit"),
    ("crouch", "spider_web_tiptoe", "testing delicate footing with low tapping paws in crouch"),
    ("stand", "trophy_lift_champion", "lifting a championship cup overhead with both front paws z=80 and wagging"),
    ("sit", "tea_too_hot", "lifting teacup to snout z=80, recoiling because it is hot, and blowing on it"),
    ("stand", "detective_magnifying_glass", "holding a magnifying glass at floor clues then standing up aha!"),
    ("stand", "lasso_cowboy", "twirling a lasso overhead in circles stir z=76 and pulling back"),
    ("sit", "choir_singer", "clasping paws politely in a sit and swaying to a hymn"),
    ("crouch", "gecko_pushup_display", "doing rhythmic territorial pushup dips from a wide crouch"),
    ("stand", "magic_hat_rabbit", "tapping a top hat twice and pulling an invisible rabbit up high z=84"),
    ("prone", "campfire_ember_watch", "resting flat in prone watching glowing embers drift left and right"),
    ("stand", "tennis_serve_ace", "tossing a tennis ball high and smashing an overhead serve"),
    ("sit", "itchy_nose_rub", "rubbing snout carefully with left or right front paw via arc"),
    ("stand", "pirate_spyglass", "holding a brass spyglass to eye z=80 on a rolling ship deck"),
    ("stand", "fashion_runway_pose", "stepping forward, striking an asymmetric shoulder pose, and turning"),
    ("sit", "clockwork_toy_windup", "moving in crisp mechanical ticks then slowing down as spring winds out"),
    ("crouch", "mouse_crumb_nibble", "hunched small nibbling a tiny crumb and glancing for cats"),
    ("stand", "firefighter_hose", "bracing wide holding a high-pressure firehose sweeping left-right"),
    ("sit", "storyteller_campfire", "gesturing dramatically with one paw while telling a ghost story"),
    ("stand", "sumo_ring_stomp", "lifting each leg for wide sumo shiko stomps wid=14"),
    ("stand", "window_hello_neighbor", "peering on tiptoes dz=12 over a fence and waving"),
    ("sit", "bowl_water_lap", "leaning snout down pitch=-18 dx=18 to lap water from a dish"),
    ("crouch", "skateboard_carve", "carving smooth S-turns left and right low on an imaginary skateboard"),
    ("stand", "confetti_throw", "scooping confetti and tossing both front paws high z=82 in celebration"),
    ("prone", "belly_rub_bliss", "resting flat in prone with happy gentle breaths and micro-nod"),
    ("stand", "conductor_train_whistle", "pulling an overhead steam-train whistle cord twice with front paw z=82"),
    ("sit", "knitting_grandma", "working invisible knitting needles smoothly with both front paws"),
    ("stand", "basketball_free_throw", "dribbling twice with tap then lifting high follow-through shot z=84"),
    ("crouch", "submarine_sonar_listen", "crouching dead quiet, tilting head to listen for distant pings"),
    ("stand", "chef_salt_sprinkle", "raising one paw high z=76 and sprinkling seasoning with dramatic flair"),
    ("sit", "yawn_and_ear_droop", "tilting snout up in a big sleepy yawn and settling softly"),
    ("stand", "crossing_guard_whistle", "stepping into crosswalk, holding stop paw high, and nodding go"),
    ("stand", "tap_dance_shuffle", "tapping alternating front paws and finishing with a stage bow"),
    ("sit", "butterfly_nose_land", "going cross-eyed still as a butterfly lands on snout, then giggling wiggle"),
    ("crouch", "panther_branch_balance", "balancing along a narrow tree branch in low crouch"),
    ("stand", "auctioneer_gavel", "pointing at bidders left and right then slamming gavel stomp sold!"),
    ("sit", "Bubble_pop_reach", "reaching high z=86 from a sit to pop floating soap bubbles"),
    ("stand", "knight_shield_brace", "raising left paw as shield and bracing wide against dragon wind"),
    ("stand", "farewell_train_platform", "stepping forward and waving goodbye as a train departs"),
]

# 15 strictly held-out unseen semantic domains reserved 100% for `val.jsonl` (OOD Generalization Eval!)
TEACHER_VAL_OOD_DOMAINS: list[tuple[str, str, str]] = [
    ("sit", "ood_origami_crane", "folding a delicate paper origami crane with front paws and holding it up"),
    ("stand", "ood_astronomer_telescope", "peering through an angled backyard telescope upward and adjusting the dial"),
    ("sit", "ood_pottery_clay_wheel", "shaping spinning clay on a potter's wheel gently with front paws"),
    ("crouch", "ood_archaeologist_fossil", "brushing dust off a fragile dinosaur fossil on the ground in crouch"),
    ("stand", "ood_lighthouse_beam", "sweeping gaze slowly like a coastal lighthouse beacon across the sea"),
    ("sit", "ood_violin_virtuoso", "drawing an imaginary violin bow smoothly across strings while swaying"),
    ("stand", "ood_penguin_ice_waddle", "taking tiny side-to-side steps and flapping flippers"),
    ("crouch", "ood_squirrel_acorn_cache", "patting soil over a hidden acorn and checking nervously for thieves"),
    ("stand", "ood_barber_scissors", "snipping imaginary barber scissors neatly around a client and stepping back"),
    ("stand", "ood_pizza_dough_spin", "kneading pizza dough and tossing it high overhead z=84"),
    ("crouch", "ood_curling_ice_sweep", "sweeping the ice briskly ahead of a sliding curling stone"),
    ("stand", "ood_trapped_mime_box", "feeling the invisible glass walls of a mime box with high front paws"),
    ("sit", "ood_bonsai_tree_prune", "inspecting a miniature bonsai tree from angles and making one careful snip"),
    ("prone", "ood_seal_beach_rest", "resting flat like a harbor seal on warm sand with peaceful breaths"),
    ("stand", "ood_orchestra_cymbal_crash", "counting rests patiently then clashing imaginary cymbals high and proud"),
]


TEACHER_BATCH_SYSTEM_PROMPT = """You are the Ainekio V2 quadruped puppetry choreographer (12 servos, 4 closed-chain legs, LCD face, NO neck servos: torso `lean` pitch/yaw/roll/dx/dy/dz IS the head & gaze!).

ALLOWED `freestyle-dsl-v1` COMMANDS (semicolon-separated on one string; NO invented keys):
- `face <happy|sad|angry|surprised|sleepy|love|excited|confused|thinking|bored|listening|curious|cute|wave|point|bow|shrug|nod|celebrate|stretch|dance|shake|surprised_motion|sad_motion|stand|sit|crouch|rest|lay_down|number_one|upright>`
- `stance <stand|sit|crouch|rest|lay_down> spd=<20..100>`
- `lean [dx=<-28..28>] [dy=<-24..24>] [dz=<-30..12>] [yaw=<-20..20>] [pitch=<-20..18>] [roll=<-15..15>] [wid=<-10..16>] [spd=<20..98>] [via]`
- `crouch [dx=<-26..26>] [dy=<-22..22>] [dz=<-6..12>] [yaw=<-20..20>] [pitch=<-14..14>] [roll=<-14..14>] [wid=<-10..16>] [spd=<20..98>] [via]`
- `paw <fl|fr|rl|rr|front> [x=<-32..76>] [y=<-36..36>] [z=<4..88>] [ox=<-20..20>] [oy=<-20..20>] [oz=<-20..20>] [pitch=<-18..18>] [yaw=<-20..20>] [roll=<-14..14>] [dz=<-16..10>] [n=<1..8>] [hz=<0.5..3.0>] [phase=<sync|alt|circle>] [spd=<20..98>] [via]`
- `stir <fl|fr|front> [x=<18..72>] [y=<-28..28>] [z=<16..76>] [r=<6..18>] [pitch=<-16..16>] [yaw=<-16..16>] [n=<1..6>] [hz=<0.6..2.6>] [spd=<20..96>]`
- `knead [amp=<10..24>] [n=<1..8>] [hz=<0.6..2.4>] [dz=<-14..8>] [pitch=<-14..14>] [spd=<20..96>]`
- `<stomp|tap|wave|scratch> <fl|fr|rl|rr|front> [x=<-20..44>] [y=<-20..20>] [z=<10..56>] [amp=<10..34>] [n=<1..8>] [hz=<0.6..2.8>] [spd=<20..96>]`
- `shrug [fl|fr|front] [amp=<10..22>] [n=<1..3>] [spd=<20..96>] [via]`
- `groove <wag|wiggle|bounce|sway|shiver|breathe|nod|headshake> [amp=<5..18>] [n=<1..6>] [hz=<0.5..3.2>] [spd=<20..96>]`
- `<bow|stretch|arch> [amp=<12..26>] [spd=<20..96>] [via]`
- `step <fwd|back|left|right> [n=<1..5>] [spd=<32..92>]`
- `step <turn_l|turn_r> [deg=<20..120>] [spd=<32..92>]`
- `hold <0.2..2.0>`

STRICT CONSISTENCY, CLAUSE-COUNT & PURE-ENGLISH LAWS:
1. PURE NATURAL ENGLISH `request`: NEVER write DSL syntax (`z=82`, `dx=`, `pitch=`, `spd=`, `wid=`, `paw via`, `fl`, `fr`, `rl`, `rr`) inside `request`! Write `request` exactly how a real human talks to a pet/companion robot, and make each of the 3 items in a triplet use DIFFERENT sentence phrasing!
2. EXACT CLAUSE COUNT: Match `Target clauses`:
   - `1` = ONE single concise action (1 motion statement + optional `hold` + final neutral `lean` reset; NO multi-step "then" chains!).
   - `2` = TWO sequential beats (`"A, then B"` -> 2 motion statements + final neutral `lean` reset).
   - `3` = THREE sequential beats (`3` motion statements + final neutral `lean` reset).
   - `4` = FOUR sequential beats (`4` motion statements + final neutral `lean` reset).
   - Do NOT emit `stance <starting_stance>` when stance does not change, and if `Starting stance=prone`, the robot is ALREADY lying flat on its belly (do NOT say "lie down").
3. `natural` style: DO NOT put ANY tempo words (`slow`, `gentle`, `soft`, `calm`, `lazy`, `fast`, `quick`, `vigorous`, `snappy`, `hard`, `sharp`) in `request`, and MUST use `spd=60..78`!
4. `slow` style: MUST include an explicit slow/gentle/hesitant/sleepy cue in `request`, and MUST use `spd=22..34`!
5. `fast` style: MUST include an explicit fast/snappy/vigorous/frantic cue in `request`, and MUST use `spd=88..96`!
6. Match limb sides (`left`=`fl`/`rl`, `right`=`fr`/`rr`, `both`=`front`/`knead` — never lift `paw front` high in `stand`), counts (`twice`=`n=2`, `three times`=`n=3`), and `groove` verbs (`wag` vs `headshake` vs `bounce` vs `nod`) 100% accurately!
7. Preserve starting stance at the end (finish with `lean dx=0 dy=0 dz=0 yaw=0 pitch=0 roll=0 spd=64`, or `dz=-2` in `crouch`; in `prone` use ONLY gentle `lean` within +-9 and `groove breathe|nod|shiver amp<=8`).

Return ONLY compact JSON: `{"items":[{"tid":1,"style":"natural","request":"...","dsl":"face ...; ..."}, ...]}`."""


def _strip_dsl_hints_from_domain_desc(desc: str) -> str:
    cleaned = re.sub(r"\b(?:dx|dy|dz|wid|spd|hz|amp|pitch|roll|yaw|z|x|y)=[-+0-9.]+(?:\.\.[-+0-9.]+)?", "", desc)
    cleaned = cleaned.replace("paw...via", "smooth 3D paw arc").replace("rl or rr", "a back leg")
    return " ".join(cleaned.split())


def query_teacher_triplet_batch(
    specs: list[tuple[str, str, str, int, bool]],
    *,
    endpoint: str = "http://127.0.0.1:8080/v1/chat/completions",
    batch_id: int = 0,
    variation_note: str = "",
    timeout_s: float = 180.0,
) -> list[list[dict]]:
    """Query `qwen4-35b-a3b` for 2..4 contrastive triplets (6..12 items: ~60% natural / ~40% extreme)."""
    if not specs:
        return []

    def _styles_for(st: str, b_idx: int) -> str:
        if st == "prone":
            return "Item 1 `natural` (spd=54..60, NO slow/gentle/calm/fast words), Item 2 `slow` (explicit sleepy/slow word, spd=24..30), Item 3 `natural` (distinct phrasing spd=54..60, NO slow/gentle/calm/fast words)"
        mod = b_idx % 3
        if mod == 0:
            return "Item 1 `natural` (NO tempo words, spd=64..76), Item 2 `slow` (explicit slow/timid/hesitant word, spd=24..32), Item 3 `fast` (explicit fast/vigorous/snappy word, spd=88..95)"
        if mod == 1:
            return "Item 1 `natural` (NO tempo words, spd=62..74), Item 2 `natural` (completely different wording & move amplitude, NO tempo words, spd=68..78), Item 3 `slow` (explicit slow/sleepy/cautious word, spd=24..32)"
        return "Item 1 `natural` (NO tempo words, spd=64..76), Item 2 `natural` (completely different wording & move amplitude, NO tempo words, spd=66..78), Item 3 `fast` (explicit fast/energetic/brisk word, spd=88..95)"

    lines_msg = [f"Variation angle: {variation_note}"]
    for idx_s, (st_s, dom_s, desc_s, cl_s, _) in enumerate(specs, start=1):
        clean_desc = _strip_dsl_hints_from_domain_desc(desc_s)
        lines_msg.append(
            f"Triplet tid={idx_s} | Starting stance=`{st_s}` | Target clauses={cl_s} beat(s) | Theme `{dom_s}`: {clean_desc}\n"
            f"  Styles for tid={idx_s}: {_styles_for(st_s, batch_id + idx_s - 1)}"
        )
    n_tot = 3 * len(specs)
    tid_summary = ", ".join(f"`tid` {i} x3" for i in range(1, len(specs) + 1))
    lines_msg.append(f"Emit {n_tot} items total ({tid_summary}) with completely distinct pure-English `request` sentences as compact JSON.")
    user_msg = "\n".join(lines_msg)

    payload = {
        "model": "qwen4-35b-a3b",
        "lora": [],
        "messages": [
            {"role": "system", "content": TEACHER_BATCH_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        "temperature": 0.78,
        "top_p": 0.92,
        "max_tokens": 520 * len(specs),
        "seed": 5000 + batch_id,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    content = (body["choices"][0]["message"].get("content") or "").strip()
    if content.startswith("```"):
        content = re.sub(r"^```[a-zA-Z]*\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
    sb = content.find("{")
    eb = content.rfind("}")
    if sb < 0 or eb <= sb:
        return []
    parsed = json.loads(content[sb : eb + 1])
    raw_items = parsed.get("items") or parsed.get("triplet") or []
    if not isinstance(raw_items, list):
        return []

    valid_faces = set(available_faces())
    face_synonyms = {
        "grin": "happy",
        "smile": "happy",
        "joy": "happy",
        "frown": "sad",
        "cry": "sad",
        "mad": "angry",
        "furious": "angry",
        "glare": "angry",
        "shock": "surprised_motion",
        "gasp": "surprised_motion",
        "startled": "surprised_motion",
        "tired": "sleepy",
        "yawn": "sleepy",
        "drowsy": "sleepy",
        "smug": "love",
        "affection": "love",
        "puzzled": "confused",
        "question": "confused",
        "ponder": "thinking",
        "focus": "thinking",
        "annoyed": "bored",
        "unimpressed": "bored",
        "sigh": "bored",
        "alert": "listening",
        "inquisitive": "curious",
        "proud": "number_one",
        "shy": "sad_motion",
    }
    bare_grooves = {"wag", "wiggle", "bounce", "sway", "shiver", "breathe", "nod", "headshake"}
    bare_stances = {"stand", "sit", "rest", "lay_down"}

    n_specs = len(specs)
    grouped: dict[int, list[dict]] = {i: [] for i in range(1, n_specs + 1)}
    for k, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            continue
        raw_tid = int(entry.get("tid", min(n_specs, (k // 3) + 1)))
        tid_num = max(1, min(n_specs, raw_tid))
        st, dom, _, _, is_ood = specs[tid_num - 1]
        req_txt = str(entry.get("request") or "").strip()
        raw_dsl = str(entry.get("dsl") or "").strip()
        if not req_txt or not raw_dsl:
            continue
        raw_dsl = re.sub(r"\s+(hold\s+[0-9.])", r"\n\1", raw_dsl.replace(";", "\n"))
        fixed_lines: list[str] = []
        preserve = True
        expected_target: str | None = None
        for ln in raw_dsl.splitlines():
            s_ln = ln.strip()
            if not s_ln:
                continue
            parts = s_ln.split()
            head = parts[0].lower()
            if head == "face" and len(parts) >= 2:
                f_tok = parts[1].lower()
                if f_tok not in valid_faces:
                    f_tok = face_synonyms.get(f_tok, "curious")
                fixed_lines.append(f"face {f_tok}")
            elif head in bare_grooves:
                fixed_lines.append(f"groove {s_ln}")
            elif head in bare_stances and (len(parts) == 1 or "=" in parts[1] or parts[1] == "via"):
                fixed_lines.append(f"stance {s_ln}")
                tgt = "prone" if head in ("rest", "lay_down") else head
                if tgt != st:
                    preserve = False
                    expected_target = tgt
            else:
                if head == "stance" and len(parts) >= 2:
                    tgt = "prone" if parts[1] in ("rest", "lay_down") else parts[1]
                    if tgt != st:
                        preserve = False
                        expected_target = tgt
                elif head == "step" and st != "stand":
                    preserve = False
                    expected_target = "stand"
                fixed_lines.append(s_ln)

        cand: dict[str, object] = {
            "id": f"teach_{batch_id:05d}_{tid_num}_{len(grouped[tid_num])}",
            "source": "teacher_triplet",
            "category": dom,
            "is_val_ood": is_ood,
            "triplet_id": f"trip_{dom}_{batch_id:05d}_{tid_num}",
            "style_tag": str(entry.get("style") or "natural"),
            "stance": st,
            "preserve_stance": preserve,
            "request": req_txt,
            "dsl": "\n".join(fixed_lines),
        }
        if expected_target is not None:
            cand["expected_target_stance"] = expected_target
        grouped[tid_num].append(cand)

    return [grouped[i] for i in range(1, n_specs + 1) if grouped[i]]


def query_teacher_pair_of_triplets(
    spec_a: tuple[str, str, str, int, bool],
    spec_b: tuple[str, str, str, int, bool],
    *,
    endpoint: str = "http://127.0.0.1:8080/v1/chat/completions",
    batch_id: int = 0,
    variation_note: str = "",
    timeout_s: float = 65.0,
) -> list[list[dict]]:
    return query_teacher_triplet_batch(
        [spec_a, spec_b],
        endpoint=endpoint,
        batch_id=batch_id,
        variation_note=variation_note,
        timeout_s=timeout_s,
    )


# ---------------------------------------------------------------------------
# Full 15,000-Row Production Dataset Orchestrator (`train`, `val`, `eval_novel_60`)
# ---------------------------------------------------------------------------


def _percentiles(vals: list[float]) -> dict[str, float]:
    if not vals:
        return {"min": 0.0, "p25": 0.0, "p50": 0.0, "p90": 0.0, "max": 0.0, "mean": 0.0}
    arr = np.asarray(vals, dtype=np.float64)
    return {
        "min": round(float(np.amin(arr)), 2),
        "p25": round(float(np.percentile(arr, 25)), 2),
        "p50": round(float(np.percentile(arr, 50)), 2),
        "p90": round(float(np.percentile(arr, 90)), 2),
        "max": round(float(np.amax(arr)), 2),
        "mean": round(float(np.mean(arr)), 2),
    }


def _ascii_bar(pct: float, width: int = 24) -> str:
    filled = int(round(max(0.0, min(100.0, pct)) / 100.0 * width))
    return "#" * filled + "." * (width - filled)


def build_full_15k_dataset(
    out_dir: Path,
    contract_out_dir: Path | None = None,
    *,
    total_target: int = 15000,
    compositional_target: int = 9000,
    teacher_target: int = 6000,
    val_target: int = 1000,
    workers: int = 8,
    seed: int = 20261225,
    teacher_endpoint: str = "http://127.0.0.1:8080/v1/chat/completions",
) -> dict:
    """Build the full 15,000-row physics-verified curriculum with concurrent `:8080` teacher + CPU MuJoCo pool."""
    from experiments.freestyle.motion_space import TOOLS

    t_start = time.perf_counter()
    rng = random.Random(seed)
    tools = list(TOOLS)
    if not any(t.get("name") == "face" for t in tools):
        tools.append(face_tool())
    encoding = ProgramEncoding(tools)

    out_dir.mkdir(parents=True, exist_ok=True)
    if contract_out_dir is not None:
        contract_out_dir.mkdir(parents=True, exist_ok=True)

    # Write contract files immediately to both directories
    for d_target in [d for d in (out_dir, contract_out_dir) if d is not None]:
        (d_target / "system.txt").write_text(DSL_SYSTEM_PROMPT + "\n")
        (d_target / "tools.json").write_text(json.dumps(tools, indent=2) + "\n")
        (d_target / "wire.json").write_text(json.dumps({"format": DSL_FORMAT}, indent=2) + "\n")
        (d_target / "grammar.gbnf").write_text(FREESTYLE_DSL_GBNF_PATH.read_text())

    # Export `eval_novel_60.jsonl` with formatted user queries so benchmark scripts can run directly
    novel_60_rows: list[dict] = []
    for b_item in EVAL_NOVEL_60_SUITE:
        b_obs = make_stance_observation(str(b_item["stance"]))
        b_query = model_query({"request": b_item["request"], "observation": b_obs}, encoding, wire_format=DSL_FORMAT)
        novel_60_rows.append(
            {
                **b_item,
                "messages": [
                    {"role": "system", "content": DSL_SYSTEM_PROMPT},
                    {"role": "user", "content": b_query},
                ],
            }
        )
    novel_60_text = "\n".join(json.dumps(r) for r in novel_60_rows) + "\n"
    (out_dir / "eval_novel_60.jsonl").write_text(novel_60_text)
    if contract_out_dir is not None:
        (contract_out_dir / "eval_novel_60.jsonl").write_text(novel_60_text)

    gate = PilotQualityGate(
        max_per_skeleton=22,
        max_per_1clause_skeleton=95,
        kin_dist_tol=0.032,
        text_jaccard_max=0.74,
        protected_benchmarks=EVAL_NOVEL_60_SUITE,
    )

    checkpoint_path = out_dir / "accepted_15k_checkpoint.jsonl"
    accepted_rows: list[dict] = []
    comp_accepted = 0
    teach_accepted = 0
    ood_teach_accepted = 0
    ood_comp_accepted = 0
    stance_counts = {"stand": 0, "sit": 0, "crouch": 0, "prone": 0}
    clause_counts = {1: 0, 2: 0, 3: 0, 4: 0}
    speed_counts = {"natural": 0, "slow": 0, "fast": 0, "contrast": 0}

    if checkpoint_path.is_file():
        for line in checkpoint_path.read_text().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            accepted_rows.append(row)
            gate.register_existing(row)
            if row.get("source") == "teacher_triplet":
                teach_accepted += 1
                if row.get("is_val_ood"):
                    ood_teach_accepted += 1
            else:
                comp_accepted += 1
                if row.get("is_val_ood"):
                    ood_comp_accepted += 1
            st_k = str(row["stance"])
            stance_counts[st_k] = stance_counts.get(st_k, 0) + 1
            kin = row.get("kinematics") or {}
            cl_k = max(1, min(4, int(kin.get("clause_count", 2))))
            clause_counts[cl_k] = clause_counts.get(cl_k, 0) + 1
            sb_k = str(kin.get("speed_bucket", "natural"))
            speed_counts[sb_k] = speed_counts.get(sb_k, 0) + 1
        print(
            f"[Resume] Loaded {len(accepted_rows)} checkpointed rows "
            f"(comp={comp_accepted}/{compositional_target}, teach={teach_accepted}/{teacher_target})",
            flush=True,
        )

    ckpt_stream = checkpoint_path.open("a", encoding="utf-8")

    # Target distributions for adaptive quota steering:
    stance_targets = {"stand": 0.48, "sit": 0.25, "crouch": 0.20, "prone": 0.07}
    clause_targets = {1: 0.25, 2: 0.35, 3: 0.25, 4: 0.15}
    speed_targets = {"natural": 0.60, "slow": 0.19, "fast": 0.14, "contrast": 0.07}
    steady_target_total = max(10, int(round(0.025 * total_target)))

    def _underfilled_choice(counts_d: dict, targets_d: dict):
        tot = max(1, sum(counts_d.values()))
        weights = []
        keys = list(targets_d.keys())
        for k in keys:
            cur_share = counts_d.get(k, 0) / tot
            deficit = max(0.01, targets_d[k] - cur_share + 0.5 * targets_d[k])
            weights.append(deficit)
        return rng.choices(keys, weights=weights, k=1)[0]

    ood_teach_target = min(val_target // 2, int(round(0.45 * val_target)))
    ood_comp_target = val_target - ood_teach_target

    def _record_row(ev: dict) -> None:
        nonlocal comp_accepted, teach_accepted, ood_teach_accepted, ood_comp_accepted
        obs = make_stance_observation(ev["initial_stance"])
        user_prompt = model_query(
            {"request": ev["request"], "observation": obs},
            encoding,
            wire_format=DSL_FORMAT,
        )
        row = {
            "id": ev["id"],
            "source": ev["source"],
            "category": ev["category"],
            "is_val_ood": bool(ev.get("is_val_ood", False)),
            "is_steady_hold": bool(ev.get("is_steady_hold", False)),
            "triplet_id": ev.get("triplet_id"),
            "style_tag": ev.get("style_tag"),
            "stance": ev["initial_stance"],
            "target_stance": ev["target_stance"],
            "request": ev["request"],
            "dsl": ev["dsl"],
            "dsl_inline": ev["dsl_inline"],
            "outer_envelope_tags": ev["outer_envelope_tags"],
            "kinematics": {
                "peak_foot_lift_z_mm": ev["peak_foot_lift_z_mm"],
                "max_paw_z_mm": ev["max_paw_z_mm"],
                "cross_midline_y_span_mm": ev["cross_midline_y_span_mm"],
                "rel_pitch_range_deg": ev["rel_pitch_range_deg"],
                "pitch_span_deg": ev["pitch_span_deg"],
                "roll_span_deg": ev["roll_span_deg"],
                "yaw_span_deg": ev["yaw_span_deg"],
                "dz_range_mm": ev["dz_range_mm"],
                "torso_z_span_mm": ev["torso_z_span_mm"],
                "peak_joint_vel_deg_s": ev["peak_joint_vel_deg_s"],
                "mean_active_joint_vel_deg_s": ev["mean_active_joint_vel_deg_s"],
                "max_joint_delta_deg": ev["max_joint_delta_deg"],
                "duration_s": ev["duration_s"],
                "distinct_motion_phases": ev["distinct_motion_phases"],
                "compile_dsl_ms": ev["compile_dsl_ms"],
                "peak_i2t_thermal_load": ev["peak_i2t_thermal_load"],
                "clause_count": ev["structural"]["clause_count"],
                "speed_bucket": ev["structural"]["speed_bucket"],
                "spd_values": ev["structural"]["spd_values"],
                "hz_values": ev["structural"]["hz_values"],
                "skeleton": ev["structural"]["skeleton"],
                "fine_skeleton": ev["structural"]["fine_skeleton"],
            },
            "messages": [
                {"role": "system", "content": DSL_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
                {"role": "assistant", "content": ev["dsl"]},
            ],
        }
        accepted_rows.append(row)
        ckpt_stream.write(json.dumps(row) + "\n")
        st_k = ev["initial_stance"]
        stance_counts[st_k] = stance_counts.get(st_k, 0) + 1
        cl_k = int(ev["structural"]["clause_count"])
        clause_counts[cl_k] = clause_counts.get(cl_k, 0) + 1
        sb_k = str(ev["structural"]["speed_bucket"])
        speed_counts[sb_k] = speed_counts.get(sb_k, 0) + 1
        if ev["source"] == "teacher_triplet":
            teach_accepted += 1
            if ev.get("is_val_ood"):
                ood_teach_accepted += 1
        else:
            comp_accepted += 1
            if ev.get("is_val_ood"):
                ood_comp_accepted += 1

    # Producer thread: streams live `qwen4-35b-a3b` contrastive triplet batches continuously from t=0!
    teacher_queue: queue.Queue[list[list[dict]]] = queue.Queue(maxsize=24)
    stop_teacher = threading.Event()

    variation_angles = [
        "Use left-side (`fl` or `rl`) limb focus and expressive mid-sequence `face` transitions",
        "Use right-side (`fr` or `rr`) limb focus and dramatic `hold` pauses",
        "Incorporate dual-paw `front` or `knead` or `shrug` gestures where natural",
        "Focus on rich 3D `paw ... via` arcs or elevated `z=70..86` reaches where natural",
        "Use vivid everyday conversational user phrasings (imperative, question, or playful roleplay)",
        "Focus on asymmetrical `yaw` + `roll` + `pitch` torso gaze and expressive attitude",
        "Incorporate bounded `step` (`turn_l`, `turn_r`, `fwd`, `back`, `left`, `right`) if starting in `stand`",
        "Use crisp specific cycle counts (`twice`, `three times`, `four times`) matched to `n=`",
    ]

    train_teacher_domains: list[tuple[str, str, str, bool]] = [
        (st, dom, desc, False) for (st, dom, desc) in TEACHER_TRAIN_DOMAINS
    ]
    ood_teacher_domains: list[tuple[str, str, str, bool]] = [
        (st, dom, desc, True) for (st, dom, desc) in TEACHER_VAL_OOD_DOMAINS
    ]

    pool = ProcessPoolExecutor(max_workers=max(1, workers)) if workers > 1 else None
    comp_idx = len(accepted_rows) * 4
    last_log_t = time.perf_counter()

    try:
        # PHASE A — Dedicated 8-worker CPU compositional sweep (zero `:8080` CPU contention!)
        while comp_accepted < compositional_target:
            c_batch_sz = max(24, workers * 10)
            cands_a: list[dict] = []
            tries_a = 0
            while len(cands_a) < c_batch_sz and tries_a < c_batch_sz * 8:
                tries_a += 1
                want_st = _underfilled_choice(stance_counts, stance_targets)
                want_cl = _underfilled_choice(clause_counts, clause_targets)
                want_sp = _underfilled_choice(speed_counts, speed_targets)
                need_steady = (
                    gate.steady_hold_count < steady_target_total
                    and (len(accepted_rows) * steady_target_total // max(1, total_target)) > gate.steady_hold_count
                )
                try:
                    cand_item = sample_compositional_candidate(
                        rng,
                        comp_idx,
                        target_stance=want_st,
                        target_clauses=1 if need_steady else want_cl,
                        target_speed_mode="natural" if need_steady else want_sp,
                        force_steady_hold=need_steady,
                    )
                    if cand_item.get("is_val_ood") and ood_comp_accepted >= ood_comp_target:
                        comp_idx += 1
                        continue
                    cands_a.append(cand_item)
                except Exception:
                    gate.reject_counts["syntax_or_compile_error"] += 1
                comp_idx += 1
            a_evals = (
                list(pool.map(_eval_worker, cands_a, chunksize=max(1, len(cands_a) // max(1, workers))))
                if pool is not None
                else [_eval_worker(c) for c in cands_a]
            )
            for ev in a_evals:
                if comp_accepted >= compositional_target:
                    break
                if ev.get("is_val_ood") and ood_comp_accepted >= ood_comp_target:
                    continue
                ok, _ = gate.try_accept(ev, max_steady_holds=steady_target_total, strict_unmarked_speed=True)
                if ok:
                    _record_row(ev)

            ckpt_stream.flush()
            now_t = time.perf_counter()
            if (now_t - last_log_t) >= 15.0 or comp_accepted >= compositional_target:
                last_log_t = now_t
                el = now_t - t_start
                tot_now = len(accepted_rows)
                nat_pct = 100.0 * speed_counts["natural"] / max(1, tot_now)
                print(
                    f"[{el:6.1f}s][Phase-A] total={tot_now}/{compositional_target + teacher_target} "
                    f"(comp={comp_accepted}/{compositional_target}, teach={teach_accepted}/{teacher_target}) | "
                    f"unique_skels={len(gate.skeleton_counts)} | natural_spd={nat_pct:.1f}% | "
                    f"clauses={clause_counts} | stances={stance_counts}",
                    flush=True,
                )

        # PHASE B — Zero-contention ping-pong `:8080` teacher harvest (workers 0% CPU during HTTP decode -> full 48 tok/s!)
        t_rng = random.Random(seed + 777 + teach_accepted)
        b_idx = teach_accepted
        stance_override_pool = ["stand"] * 48 + ["sit"] * 25 + ["crouch"] * 20 + ["prone"] * 7
        clause_pool = [1] * 28 + [2] * 36 + [3] * 23 + [4] * 13

        while teach_accepted < teacher_target:
            active_pool = list(train_teacher_domains)
            if ood_teach_accepted < ood_teach_target:
                active_pool.extend(ood_teacher_domains)
            t_rng.shuffle(active_pool)

            for i in range(0, len(active_pool) - 3, 4):
                if teach_accepted >= teacher_target:
                    break
                if ood_teach_accepted >= ood_teach_target and any(active_pool[i + j][3] for j in range(4)):
                    break
                specs_batch: list[tuple[str, str, str, int, bool]] = []
                for j in range(4):
                    st_def, dom_j, desc_j, ood_j = active_pool[i + j]
                    st_j = (
                        st_def
                        if (st_def == "prone" or "graze" in dom_j or "peck" in dom_j or "lap" in dom_j)
                        else (st_def if t_rng.random() < 0.65 else _underfilled_choice(stance_counts, stance_targets))
                    )
                    if st_j == "prone" and ("paw" in desc_j or "step" in desc_j or "stir" in desc_j):
                        st_j = st_def
                    cl_j = 1 if (st_j == "prone" and t_rng.random() < 0.55) else (
                        _underfilled_choice(clause_counts, clause_targets)
                        if t_rng.random() < 0.70
                        else t_rng.choice(clause_pool)
                    )
                    specs_batch.append((st_j, dom_j, desc_j, cl_j, ood_j))

                var_note = variation_angles[b_idx % len(variation_angles)]
                b_idx += 1
                triplets: list[list[dict]] = []
                try:
                    # Workers are completely idle here -> `llama-server` gets all 8 physical cores!
                    triplets = query_teacher_triplet_batch(
                        specs_batch,
                        endpoint=teacher_endpoint,
                        batch_id=b_idx,
                        variation_note=var_note,
                        timeout_s=180.0,
                    )
                except Exception as exc:
                    print(f"[Teacher Phase-B] 4-triplet retry on batch {b_idx}: {exc}", flush=True)
                    try:
                        triplets = query_teacher_triplet_batch(
                            specs_batch[:2],
                            endpoint=teacher_endpoint,
                            batch_id=b_idx + 50000,
                            variation_note=var_note,
                            timeout_s=180.0,
                        )
                    except Exception as exc2:
                        print(f"[Teacher Phase-B] HTTP warning on batch {b_idx}: {exc2}", flush=True)
                        continue

                if not triplets:
                    continue

                flat_t: list[dict] = []
                slices_t: list[tuple[int, int]] = []
                for grp in triplets:
                    s0 = len(flat_t)
                    flat_t.extend(grp)
                    slices_t.append((s0, len(flat_t)))
                t_evals = list(pool.map(_eval_worker, flat_t)) if pool is not None else [_eval_worker(c) for c in flat_t]
                for s0, s1 in slices_t:
                    if teach_accepted >= teacher_target:
                        break
                    grp_evals = t_evals[s0:s1]
                    phys_ok = []
                    for ev in grp_evals:
                        if not ev.get("passed", False):
                            gate.try_accept(ev, max_steady_holds=steady_target_total)
                        else:
                            phys_ok.append(ev)
                    if len(phys_ok) >= 2:
                        sep_ok, _ = verify_contrastive_triplet_separation(phys_ok)
                        if not sep_ok:
                            gate.reject_counts["triplet_separation_failed"] += 1
                            phys_ok = phys_ok[:1]
                    for ev in phys_ok:
                        if teach_accepted >= teacher_target:
                            break
                        if ev.get("is_val_ood") and ood_teach_accepted >= ood_teach_target:
                            continue
                        ok, _ = gate.try_accept(ev, max_steady_holds=steady_target_total, strict_unmarked_speed=True)
                        if ok:
                            _record_row(ev)

                ckpt_stream.flush()
                now_t = time.perf_counter()
                if (now_t - last_log_t) >= 15.0 or teach_accepted >= teacher_target:
                    last_log_t = now_t
                    el = now_t - t_start
                    tot_now = len(accepted_rows)
                    nat_pct = 100.0 * speed_counts["natural"] / max(1, tot_now)
                    print(
                        f"[{el:6.1f}s][Phase-B] total={tot_now}/{compositional_target + teacher_target} "
                        f"(comp={comp_accepted}/{compositional_target}, teach={teach_accepted}/{teacher_target}, ood={ood_teach_accepted + ood_comp_accepted}) | "
                        f"unique_skels={len(gate.skeleton_counts)} | natural_spd={nat_pct:.1f}% | "
                        f"clauses={clause_counts} | stances={stance_counts}",
                        flush=True,
                    )
    finally:
        ckpt_stream.close()
        if pool is not None:
            pool.shutdown(wait=True)

    # --- Strict OOD Train / Val Split (`val_target` = 1,000 OOD rows; `train` = remaining 14,000 rows) ---
    ood_rows = [r for r in accepted_rows if r.get("is_val_ood")]
    in_dist_rows = [r for r in accepted_rows if not r.get("is_val_ood")]
    rng.shuffle(ood_rows)
    rng.shuffle(in_dist_rows)

    if len(ood_rows) >= val_target:
        val_rows = ood_rows[:val_target]
        # Keep held-out OOD domains strictly out of train_rows; only overflow compositional pairings if needed,
        # or top up train from in_dist_rows:
        extra_comp_ood = [r for r in ood_rows[val_target:] if r["source"] == "compositional"]
        train_rows = in_dist_rows + extra_comp_ood
    else:
        # Hold out entire remaining least-frequent categories into val so zero category leaks
        val_rows = list(ood_rows)
        cat_groups: dict[str, list[dict]] = {}
        for r in in_dist_rows:
            cat_groups.setdefault(str(r["category"]), []).append(r)
        for cat_k, grp in sorted(cat_groups.items(), key=lambda kv: len(kv[1])):
            if len(val_rows) + len(grp) <= val_target + 25 and len(val_rows) < val_target:
                val_rows.extend(grp)
                cat_groups.pop(cat_k, None)
        train_rows = [r for grp in cat_groups.values() for r in grp]
        if len(val_rows) > val_target:
            train_rows.extend(val_rows[val_target:])
            val_rows = val_rows[:val_target]

    rng.shuffle(train_rows)
    rng.shuffle(val_rows)

    train_jsonl = "\n".join(json.dumps({"id": r["id"], "stance": r["stance"], "source": r["source"], "category": r["category"], "request": r["request"], "dsl": r["dsl"], "messages": r["messages"]}) for r in train_rows) + "\n"
    val_jsonl = "\n".join(json.dumps({"id": r["id"], "stance": r["stance"], "source": r["source"], "category": r["category"], "request": r["request"], "dsl": r["dsl"], "messages": r["messages"]}) for r in val_rows) + "\n"

    (out_dir / "train.jsonl").write_text(train_jsonl)
    (out_dir / "val.jsonl").write_text(val_jsonl)
    if contract_out_dir is not None:
        (contract_out_dir / "train.jsonl").write_text(train_jsonl)
        (contract_out_dir / "val.jsonl").write_text(val_jsonl)

    tot_final = max(1, len(accepted_rows))
    unique_skels = len({r["kinematics"]["skeleton"] for r in accepted_rows})
    unique_fine_skels = len({r["kinematics"]["fine_skeleton"] for r in accepted_rows})
    outer_cnt = sum(1 for r in accepted_rows if len(r.get("outer_envelope_tags") or ()) > 0)

    manifest = {
        "format": DSL_FORMAT,
        "version": "freestyle-dsl-v1-20261225",
        "total_accepted": len(accepted_rows),
        "train_count": len(train_rows),
        "val_count": len(val_rows),
        "eval_novel_60_count": len(novel_60_rows),
        "sources": {
            "compositional": comp_accepted,
            "teacher_triplet": teach_accepted,
        },
        "unique_dsl_skeletons": unique_skels,
        "unique_fine_dsl_skeletons": unique_fine_skels,
        "steady_hold_count": gate.steady_hold_count,
        "steady_hold_pct": round(100.0 * gate.steady_hold_count / tot_final, 2),
        "outer_envelope_pct": round(100.0 * outer_cnt / tot_final, 2),
        "stance_distribution": {
            k: {"count": v, "pct": round(100.0 * v / tot_final, 2)} for k, v in stance_counts.items()
        },
        "clause_distribution": {
            str(k): {"count": v, "pct": round(100.0 * v / tot_final, 2)} for k, v in clause_counts.items()
        },
        "speed_distribution": {
            k: {"count": v, "pct": round(100.0 * v / tot_final, 2)} for k, v in speed_counts.items()
        },
        "reject_counts": dict(gate.reject_counts),
        "elapsed_seconds": round(time.perf_counter() - t_start, 1),
    }
    manifest_json = json.dumps(manifest, indent=2) + "\n"
    (out_dir / "manifest.json").write_text(manifest_json)
    if contract_out_dir is not None:
        (contract_out_dir / "manifest.json").write_text(manifest_json)
    return manifest


_WORKER_ORACLE: HeadlessMuJoCoOracle | None = None


def _eval_worker(item: dict) -> dict:
    global _WORKER_ORACLE
    if _WORKER_ORACLE is None:
        _WORKER_ORACLE = HeadlessMuJoCoOracle()
    return _WORKER_ORACLE.evaluate_dsl(item)


def run_smoke_suite() -> dict:
    oracle = HeadlessMuJoCoOracle()
    results = [oracle.evaluate_dsl(item) for item in SMOKE_CHOREOGRAPHIES]
    all_passed = all(r["passed"] for r in results)
    summary = {
        "count": len(results),
        "passed": sum(1 for r in results if r["passed"]),
        "all_passed": all_passed,
        "max_compile_dsl_ms": max(r["compile_dsl_ms"] for r in results),
        "mean_compile_dsl_ms": round(sum(r["compile_dsl_ms"] for r in results) / len(results), 3),
        "max_i2t_thermal_load": max(r["peak_i2t_thermal_load"] for r in results),
        "max_paw_z_mm": max(r["max_paw_z_mm"] for r in results),
        "max_torso_z_span_mm": max(r["torso_z_span_mm"] for r in results),
        "max_pitch_span_deg": max(r["pitch_span_deg"] for r in results),
        "mean_dsl_tokens": round(sum(r["dsl_tokens_approx"] for r in results) / len(results), 1),
        "results": results,
    }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Physics-verified Full-ROM freestyle-dsl-v1 15k dataset builder")
    parser.add_argument("--smoke", action="store_true", help="Run 10-program headless MuJoCo + I2t smoke test")
    parser.add_argument("--full-15k", action="store_true", help="Run full 15,000-row compositional + teacher dataset build")
    parser.add_argument("--total-count", type=int, default=15000)
    parser.add_argument("--compositional-count", type=int, default=9000)
    parser.add_argument("--teacher-count", type=int, default=6000)
    parser.add_argument("--val-count", type=int, default=1000)
    parser.add_argument("--teacher-endpoint", type=str, default="http://127.0.0.1:8080/v1/chat/completions")
    parser.add_argument("--workers", type=int, default=8, help="Parallel CPU MuJoCo workers")
    parser.add_argument("--seed", type=int, default=20261225)
    parser.add_argument("--out", type=Path, default=ROOT / "build/freestyle-dsl-v1-dataset")
    parser.add_argument(
        "--contract-out",
        type=Path,
        default=ROOT / "experiments/freestyle/artifacts/freestyle-dsl-v1-20261225/dataset",
    )
    args = parser.parse_args()

    if args.smoke:
        summary = run_smoke_suite()
        print(json.dumps(summary, indent=2))
        if not summary["all_passed"]:
            raise SystemExit(1)
        return

    manifest = build_full_15k_dataset(
        args.out,
        contract_out_dir=args.contract_out,
        total_target=args.total_count,
        compositional_target=args.compositional_count,
        teacher_target=args.teacher_count,
        val_target=args.val_count,
        workers=max(1, args.workers),
        seed=args.seed,
        teacher_endpoint=args.teacher_endpoint,
    )
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
