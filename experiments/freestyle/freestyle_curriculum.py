"""Broad V2 twelve-servo Freestyle curriculum for natural-language generalization.

Every example is offline-authored and verified through the exact runtime
ProgramEncoding schema, geometric compiler (compile_motion + four-bar IK/FK),
and V2 servo operating margins before export. Geometric compilation does not
establish physical contact, balance, or hardware qualification.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import random
from pathlib import Path

from jsonschema import Draft202012Validator

from .compact_wire import COMPACT_FORMAT, ProgramEncoding, model_query
from .face_contract import face_tool
from .generator import argument_schema
from .kinematics import foot_positions
from .motion_space import TOOLS
from .observations import enrich, joint_state
from .program import compile_motion
from .runtime import JOINTS, compact

CONTRACT = [*TOOLS, face_tool()]
ENCODING = ProgramEncoding(CONTRACT)
VALIDATOR = Draft202012Validator(ENCODING.schema(argument_schema))

# Legacy reference gestures superseded by cleaner, origin-aware freestyle_* families.
# Keeping both creates conflicting multi-target supervision on identical prompts.
SUPERSEDED_LEGACY_MOTIONS = frozenset({
    'bow', 'crouch', 'curious', 'dance', 'dead', 'lay_down', 'nod',
    'point', 'pushup', 'rest', 'sit', 'stand', 'stretch', 'surprised', 'wave',
})
# Legacy gestures with no freestyle_* replacement; preserved cleanly on motion-targets-v2.
UNIQUE_LEGACY_MOTIONS = frozenset({
    'celebrate', 'cute', 'freaky', 'sad', 'shake', 'shrug', 'swim', 'upright', 'worm',
})

STAND_ANGLES = [0.0, -5.46, -62.08] * 4
SIT_ANGLES = [0.0, -21.8, -10.64, 0.0, -21.8, -10.64, 0.0, 13.74, -65.79, 0.0, 13.74, -65.79]
CROUCH_ANGLES = [0.0, -21.5, -36.0, 0.0, -21.5, -36.0, 0.0, -21.5, -36.0, 0.0, -21.5, -36.0]
REST_ANGLES = [0.0, -21.8, 19.98] * 4
LAY_DOWN_ANGLES = [-28.0, 33.34, 50.91] * 4
DEAD_ANGLES = [-28.0, 33.34, 50.91, -28.0, 33.34, 50.91, -23.33, 72.0, 62.0, -23.33, 72.0, 62.0]
DEEP_SQUAT_ANGLES = [0.0, -14.0, 26.0, 0.0, -14.0, 26.0, 0.0, -12.0, 22.0, 0.0, -12.0, 22.0]
WIDE_STANCE_ANGLES = [-10.03, 7.75, -81.42] * 4

SPLAYED_STAND_PRESETS = (
    [-40.91, -1.01, -59.84, -12.44, -0.71, -61.42, -12.37, -6.78, -60.25, -17.82, -1.15, -61.68],
    [-12.44, -0.71, -61.42, -40.91, -1.01, -59.84, -17.82, -1.15, -61.68, -12.37, -6.78, -60.25],
    [-26.28, -6.14, -56.90, -3.85, -14.41, -60.46, -6.57, 6.23, -61.42, -14.20, 0.39, -68.86],
    [-3.85, -14.41, -60.46, -26.28, -6.14, -56.90, -14.20, 0.39, -68.86, -6.57, 6.23, -61.42],
    [22.0, -1.5, -60.0, -18.0, -9.5, -62.5, -28.0, 0.0, -59.5, 14.0, -4.0, -61.0],
    [-18.0, -9.5, -62.5, 22.0, -1.5, -60.0, 14.0, -4.0, -61.0, -28.0, 0.0, -59.5],
    [-10.03, 7.75, -81.42, -10.03, 7.75, -81.42, -10.03, 7.75, -81.42, -10.03, 7.75, -81.42],
    [16.0, -10.0, -62.0, -22.0, -1.0, -59.0, 18.0, -8.0, -63.0, -31.0, 2.0, -58.5],
)

STARTING_POSES = {
    'stand': STAND_ANGLES,
    'splayed_stand': SPLAYED_STAND_PRESETS[0],
    'sit': SIT_ANGLES,
    'crouch': CROUCH_ANGLES,
    'rest': REST_ANGLES,
    'lay_down': LAY_DOWN_ANGLES,
    'dead': DEAD_ANGLES,
}

POSTURE_FACES = {
    'stand': 'stand',
    'splayed_stand': 'stand',
    'sit': 'sit',
    'crouch': 'crouch',
    'rest': 'rest',
    'lay_down': 'lay_down',
    'dead': 'dead',
}


def op(name: str, **arguments):
    if name in ('move', 'pose', 'oscillate', 'feet', 'body'):
        arguments.setdefault('taper_deg', 0)
    return {'name': name, 'arguments': arguments}


def face(expr: str):
    return op('face', expr=expr)


def hold(seconds: float):
    return op('hold', seconds=round(seconds, 2))


def stand_pose(speed_pct: int = 65, taper_deg: float = 0):
    return op('pose', joints=list(JOINTS), angles_deg=list(STAND_ANGLES),
              reference='absolute', speed_pct=speed_pct, taper_deg=taper_deg)


def leg_joints(leg: str):
    return [f'{leg}_shoulder', f'{leg}_carrier', f'{leg}_crank']


def front_joints():
    return [*leg_joints('front_left'), *leg_joints('front_right')]


def rear_joints():
    return [*leg_joints('rear_left'), *leg_joints('rear_right')]


def sit_brace_enter(speed_pct: int = 65):
    """Unloaded rear-leg step-in into seated rear brace so both front paws are free."""
    return [
        op('pose', joints=['rear_left_carrier', 'rear_left_crank'],
           angles_deg=[-8.32, -1.99], reference='absolute', speed_pct=speed_pct),
        op('pose', joints=['rear_left_carrier', 'rear_left_crank'],
           angles_deg=[23.24, 7.15], reference='absolute', speed_pct=speed_pct),
        op('pose', joints=['rear_right_carrier', 'rear_right_crank'],
           angles_deg=[-8.32, -1.99], reference='absolute', speed_pct=speed_pct),
        op('pose', joints=['rear_right_carrier', 'rear_right_crank'],
           angles_deg=[23.24, 7.15], reference='absolute', speed_pct=speed_pct),
        op('pose', joints=['rear_left_carrier', 'rear_left_crank',
                           'rear_right_carrier', 'rear_right_crank',
                           'front_left_carrier', 'front_left_crank',
                           'front_right_carrier', 'front_right_crank'],
           angles_deg=[-22.5, -12.0, -22.5, -12.0, 14.0, -64.0, 14.0, -64.0],
           reference='absolute', speed_pct=speed_pct, taper_deg=2),
    ]


def sit_brace_exit(speed_pct: int = 65):
    """Return front paws to support and step rear legs cleanly back to nominal stand."""
    return [
        op('pose', joints=front_joints(),
           angles_deg=[0.0, 14.0, -64.0, 0.0, 14.0, -64.0],
           reference='absolute', speed_pct=speed_pct),
        op('pose', joints=['rear_left_carrier', 'rear_left_crank',
                           'rear_right_carrier', 'rear_right_crank',
                           'front_left_carrier', 'front_left_crank',
                           'front_right_carrier', 'front_right_crank'],
           angles_deg=[23.24, 7.15, 23.24, 7.15, -5.46, -62.08, -5.46, -62.08],
           reference='absolute', speed_pct=speed_pct),
        op('pose', joints=['rear_left_carrier', 'rear_left_crank'],
           angles_deg=[-8.32, -32.0], reference='absolute', speed_pct=speed_pct),
        op('pose', joints=['rear_left_carrier', 'rear_left_crank'],
           angles_deg=[-5.46, -62.08], reference='absolute', speed_pct=speed_pct),
        op('pose', joints=['rear_right_carrier', 'rear_right_crank'],
           angles_deg=[-8.32, -32.0], reference='absolute', speed_pct=speed_pct),
        op('pose', joints=['rear_right_carrier', 'rear_right_crank'],
           angles_deg=[-5.46, -62.08], reference='absolute', speed_pct=speed_pct),
    ]


def weight_shift_for(leg: str, speed_pct: int = 65):
    """Shift COM onto the three supporting legs before lifting one leg, plus inverse."""
    dx = -8 if leg.startswith('front_') else 8
    dy = 8 if leg.endswith('_right') else -8
    enter = op('body', translation_mm=[dx, dy, 0], rotation_deg=[0, 0, 0],
               legs=[], foot_offsets_mm=[], speed_pct=speed_pct)
    leave = op('body', translation_mm=[-dx, -dy, 0], rotation_deg=[0, 0, 0],
               legs=[], foot_offsets_mm=[], speed_pct=speed_pct)
    return enter, leave


def foot_Waypoints(leg: str, waypoints: list[list[float]], speed_pct: int = 70, taper_deg: float = 0):
    """Relative Cartesian offsets along closed or open waypoints starting at [0,0,0]."""
    pts = [[0.0, 0.0, 0.0], *waypoints]
    return [
        op('feet', legs=[leg],
           offsets_mm=[[round(b - a, 2) for a, b in zip(p, q)]],
           speed_pct=speed_pct, taper_deg=taper_deg)
        for p, q in zip(pts, pts[1:])
        if any(abs(b - a) > 0.01 for a, b in zip(p, q))
    ]


P4_FEATURES = [
    'motion_targets_v1', 'motion_curves_v1', 'command_deadline_v1', 'body_capabilities_v1',
    'body_commands_v1', 'body_calibration_v2', 'storage_control_v1', 'walk_controls_v2',
    'walk_steering_v1', 'walk_lateral_v1', 'walk_nominal_v1', 'run_gait_v1', 'crab_gait_v1',
    'motion_speed_v1', 'joint_speed_limit_v1', 'balance_control_v1', 'balance_tuning_v1',
    'balance_feedback_v1', 'walking_feedback_v1', 'servo_feedback_v1', 'robot_settings_v1',
    'camera_profiles_v1', 'camera_adaptive_v1', 'camera_motion_exposure_v1',
    'gateway_switching_v1', 'audio_input_v1', 'face_feedback_v1',
]

POSE_SEED_OFFSET = {'stand': 101, 'splayed_stand': 157, 'sit': 211, 'crouch': 307, 'rest': 401, 'lay_down': 509, 'dead': 613}
JOINT_CLAMP_BOUNDS = ((-96.0, 86.5), (-23.0, 163.5), (-118.0, 75.0))


def _euler_to_wxyz(roll_deg: float, pitch_deg: float, yaw_deg: float) -> list[float]:
    cr, sr = math.cos(math.radians(roll_deg) * 0.5), math.sin(math.radians(roll_deg) * 0.5)
    cp, sp = math.cos(math.radians(pitch_deg) * 0.5), math.sin(math.radians(pitch_deg) * 0.5)
    cy, sy = math.cos(math.radians(yaw_deg) * 0.5), math.sin(math.radians(yaw_deg) * 0.5)
    return [
        round(cr * cp * cy + sr * sp * sy, 6),
        round(sr * cp * cy - cr * sp * sy, 6),
        round(cr * sp * cy + sr * cp * sy, 6),
        round(cr * cp * sy - sr * sp * cy, 6),
    ]


def synthetic_observation(pose_name: str = 'stand', seed: int = 0):
    if pose_name == 'splayed_stand':
        angles = list(SPLAYED_STAND_PRESETS[max(0, seed) % len(SPLAYED_STAND_PRESETS)])
    else:
        angles = STARTING_POSES[pose_name]
    if seed <= 0:
        joints = {}
        for idx, (name, base) in enumerate(zip(JOINTS, angles)):
            val = round(base, 2)
            joints[name] = {
                'model_deg': val,
                'commanded_model_deg': val,
                'home_deg': round([0.0, -30.87, -117.68][idx % 3], 2),
                'calibrated': True,
                'in_calibrated_range': True,
                'feedback_usable': True,
                'feedback_range_deg': [-98.0, 90.0] if idx % 3 == 0 else ([-25.0, 168.0] if idx % 3 == 1 else [-108.0, 80.0]),
                'arrival_tolerance_deg': 4.5,
            }
        return {
            'model': 'v2-12servo',
            'features': ['motion_targets_v1', 'motion_curves_v1'],
            'joint_speed_limit_deg_s': 2000,
            'imu': {'available': True, 'fresh': True, 'frame': 'body_nominal',
                    'orientation_wxyz': [1.0, 0.0, 0.0, 0.0], 'angular_rate_rad_s': [0.0, 0.0, 0.0]},
            'feedback': {'enabled': True, 'stalled_joints': 0, 'waiting_joints': 0},
            'joints': joints,
        }

    rng = random.Random(seed * 2654435761 + POSE_SEED_OFFSET.get(pose_name, 0))
    p4_mode = (seed % 4 != 0)
    cal_roll = rng.random()
    installed_cal = p4_mode and (cal_roll < 0.35)
    firmware_stand = p4_mode and not installed_cal and pose_name == 'stand' and (cal_roll < 0.72)
    installed_ranges = (
        [-113.4, 93.6], [-35.37, 171.63], [-111.38, 95.62],
        [-103.5, 103.5], [-23.22, 183.78], [-112.28, 94.72],
        [-103.5, 103.5], [-36.27, 170.73], [-122.18, 84.82],
        [-108.0, 99.0], [-36.27, 170.73], [-124.43, 82.57],
    )
    tol = rng.choices([18.0, 16.2, 9.0, 4.5], weights=[3, 4, 2, 1])[0] if p4_mode else 4.5
    speed_limit = rng.choices([2000, 545.45, 900], weights=[5, 4, 1])[0] if p4_mode else 2000
    joints = {}
    for idx, (name, base) in enumerate(zip(JOINTS, angles)):
        lo_bound, hi_bound = JOINT_CLAMP_BOUNDS[idx % 3]
        if installed_cal and pose_name == 'stand':
            base_cmd = (0.0, -5.46, -62.08)[idx % 3]
        elif firmware_stand:
            base_cmd = (0.0, -5.42, -62.12)[idx % 3]
        else:
            base_cmd = base
        cmd_jitter = rng.choice([-0.05, -0.02, 0.0, 0.02, 0.05]) if (p4_mode and (abs(base_cmd) > 0.01 or installed_cal or firmware_stand)) else 0.0
        cmd = round(min(hi_bound, max(lo_bound, base_cmd + cmd_jitter)), 2)
        err_span = 2.0 if pose_name == 'stand' else 0.7
        err = rng.uniform(-err_span, err_span) if p4_mode else rng.uniform(-0.45, 0.45)
        val = round(min(hi_bound, max(lo_bound, cmd + err)), 2)
        if installed_cal or firmware_stand:
            cal_delta = rng.choice([-0.45, 0.0, 0.0, 0.45])
            fb_range = [round(installed_ranges[idx][0] + cal_delta, 2), round(installed_ranges[idx][1] + cal_delta, 2)]
        elif p4_mode:
            base_lo = (-108.0, -33.0, -118.0)[idx % 3]
            cal_lo = round(base_lo + rng.uniform(-6.0, 6.0), 2)
            fb_range = [cal_lo, round(cal_lo + 207.0, 2)]
        else:
            fb_range = [-98.0, 90.0] if idx % 3 == 0 else ([-25.0, 168.0] if idx % 3 == 1 else [-108.0, 80.0])
        j_entry = {
            'model_deg': val,
            'commanded_model_deg': 0 if (firmware_stand and idx % 3 == 0) else cmd,
            'home_deg': round([0.0, -30.87, -117.68][idx % 3], 2),
            'calibrated': True,
            'in_calibrated_range': True,
            'feedback_usable': True,
            'feedback_range_deg': fb_range,
            'arrival_tolerance_deg': tol,
        }
        if p4_mode:
            j_entry['filtered_model_deg'] = val if firmware_stand else round(min(hi_bound, max(lo_bound, val + rng.uniform(-1.6, 1.6))), 2)
            j_entry['velocity_deg_s'] = 0 if (firmware_stand and seed % 2 == 0) else round(rng.uniform(-11.0, 11.0), 2)
            j_entry['feedback_faults'] = []
        joints[name] = j_entry

    if not p4_mode:
        roll_deg = rng.uniform(-1.2, 1.2)
        pitch_deg = rng.uniform(-1.2, 1.2)
        return {
            'model': 'v2-12servo',
            'features': ['motion_targets_v1', 'motion_curves_v1'],
            'joint_speed_limit_deg_s': 2000,
            'imu': {'available': True, 'fresh': True, 'frame': 'body_nominal',
                    'orientation_wxyz': _euler_to_wxyz(roll_deg, pitch_deg, 0.0),
                    'angular_rate_rad_s': [round(rng.uniform(-0.008, 0.008), 6) for _ in range(3)]},
            'feedback': {'enabled': True, 'stalled_joints': 0, 'waiting_joints': 0},
            'joints': joints,
        }

    roll_deg = rng.uniform(-2.8, 2.8)
    pitch_deg = rng.uniform(-2.4, 2.4)
    yaw_deg = rng.uniform(-6.0, 6.0)
    rr, pr = math.radians(roll_deg), math.radians(pitch_deg)
    accel = [
        round(-9.81 * math.sin(pr) + rng.uniform(-0.18, 0.18), 6),
        round(9.81 * math.sin(rr) * math.cos(pr) + rng.uniform(-0.18, 0.18), 6),
        round(9.81 * math.cos(rr) * math.cos(pr) + rng.uniform(-0.12, 0.12), 6),
    ]
    feedback = {'enabled': True, 'no_progress_ms': 3000, 'waiting_joints': 0}
    if seed % 3 == 0:
        stall_bit = 1 << rng.randrange(len(JOINTS))
        age_us = rng.randint(1_500_000, 180_000_000)
        dev_us = age_us + rng.randint(10_000_000, 90_000_000)
        feedback['stalled_joints'] = stall_bit
        feedback['device_us'] = dev_us
        feedback['stall_clock_us'] = dev_us - age_us
    else:
        feedback['stalled_joints'] = 0

    return {
        'model': 'v2-12servo',
        'expected_up': None,
        'joint_speed_limit_deg_s': speed_limit,
        'features': list(P4_FEATURES),
        'trajectory_progress': None,
        'imu': {
            'available': True,
            'fresh': True,
            'age_us': rng.randint(850, 4200),
            'frame': 'body_nominal',
            'orientation_wxyz': _euler_to_wxyz(roll_deg, pitch_deg, yaw_deg),
            'angular_rate_rad_s': [round(rng.uniform(-0.015, 0.015), 6) for _ in range(3)],
            'acceleration_m_s2': accel,
            'calibration_applied': True,
            'gyro_recovery': False,
            'acceleration_recovery': False,
            'accelerometer_ignored': False,
        },
        'feedback': feedback,
        'joints': joints,
    }


def validate_program(program: list[dict], start_pose_name: str = 'stand', *, obs: dict | None = None):
    if any(action['name'] == 'release' for action in program):
        raise ValueError('Custom curriculum must not emit servo release')
    encoded = ENCODING.encode(program)
    VALIDATOR.validate(encoded)
    check_obs_list = [obs] if obs is not None else [synthetic_observation(start_pose_name, seed=0)]
    for check_obs in check_obs_list:
        planned = None
        for index, action in enumerate(program):
            name = action['name']
            if name == 'feet':
                for off in action['arguments']['offsets_mm']:
                    if not (-58.0 <= float(off[2]) <= 58.0):
                        raise ValueError(
                            f'Step {index} (feet) excessive single-step Z delta {off[2]} mm (must stay within [-58, +58] mm)'
                        )
            if name in ('move', 'pose', 'oscillate', 'feet', 'body'):
                compiled = compile_motion(action, check_obs, planned)
                planned = compiled['end']
                end_frame = [round(planned[j] * 100) for j in JOINTS]
                raw_frames = [frame for _, frame in compiled['frames']]
                check_frames = [*raw_frames, end_frame]
                for frame in check_frames:
                    for leg_idx in range(4):
                        sh = frame[3 * leg_idx] / 100.0
                        ca = frame[3 * leg_idx + 1] / 100.0
                        cr = frame[3 * leg_idx + 2] / 100.0
                        if not (-98.5 <= sh <= 89.0 and -23.2 <= ca <= 166.0 and -122.0 <= cr <= 82.0):
                            raise ValueError(
                                f'Step {index} ({name}) out of V2 bounds on leg {leg_idx}: '
                                f'sh={sh:.2f}, ca={ca:.2f}, cr={cr:.2f}'
                            )
                fk_frames = [end_frame]
                if raw_frames:
                    fk_frames.append(raw_frames[0])
                    fk_frames.append(raw_frames[len(raw_frames) // 2])
                for frame in fk_frames:
                    feet = foot_positions({j: q / 100.0 for j, q in zip(JOINTS, frame)})
                    if not all(math.isfinite(v) for pt in feet.values() for v in pt):
                        raise ValueError(f'Nonfinite FK at step {index}')
            elif name in ('stand', 'gait'):
                planned = dict(zip(JOINTS, STAND_ANGLES))
    return encoded


STATEFUL_OR_EXPLICIT_END_FAMILIES = {
    'stop_and_faces',
    'direct_joint_control',
    'posture_stand_hold',
    'posture_sit_hold',
    'posture_lay_down_hold',
    'posture_play_dead_hold',
    'posture_crouch_rest_hold',
    'seated_gesture_chains',
    'party_and_collapse_arcs',
    'recovery_and_revival_arcs',
    'posture_transition_chains',
}

SEATED_FRONT_PAW_FAMILIES = {
    'wave_right_hand',
    'wave_left_hand',
    'standing_right_hand',
    'standing_left_hand',
    'high_five',
    'fist_bump',
    'beckon_come_here',
}


def _starts_with_sit_brace_enter(prog: list[dict]) -> bool:
    if len(prog) < 7 or prog[0]['name'] != 'face':
        return False
    enter_ref = sit_brace_enter(65)
    for step, ref in zip(prog[1:6], enter_ref):
        if step['name'] != 'pose' or step['arguments'].get('joints') != ref['arguments']['joints']:
            return False
        if step['arguments'].get('angles_deg') != ref['arguments']['angles_deg']:
            return False
    return True


def _ends_with_sit_brace_exit(prog: list[dict]) -> bool:
    if len(prog) < 8 or prog[-1]['name'] != 'face':
        return False
    exit_ref = sit_brace_exit(65)
    for step, ref in zip(prog[-7:-1], exit_ref):
        if step['name'] != 'pose' or step['arguments'].get('joints') != ref['arguments']['joints']:
            return False
        if step['arguments'].get('angles_deg') != ref['arguments']['angles_deg']:
            return False
    return True


def _seated_front_paw_adaptation(curriculum_family: str, prog: list[dict], origin_deg: list[float]) -> list[dict]:
    side = 'left' if 'left' in curriculum_family else 'right'
    leg = f'front_{side}'
    lead_face = prog[0] if prog and prog[0]['name'] == 'face' else face('happy')
    return_pose = op('pose', joints=list(JOINTS), angles_deg=list(SIT_ANGLES), reference='absolute', speed_pct=65)
    if curriculum_family in ('wave_right_hand', 'wave_left_hand'):
        osc = next((a for a in prog if a['name'] == 'oscillate'), None)
        cyc = osc['arguments'].get('cycles', 3) if osc else 3
        spd = osc['arguments'].get('speed_pct', 75) if osc else 75
        return [
            lead_face,
            op('pose', joints=leg_joints(leg), angles_deg=[-55.0, 46.0, 14.0], reference='absolute', speed_pct=spd),
            op('oscillate', joint=f'{leg}_shoulder', amplitude_deg=26, cycles=cyc, speed_pct=spd),
            return_pose,
            face('sit'),
        ]
    if curriculum_family in ('standing_right_hand', 'standing_left_hand'):
        has_osc = any(a['name'] == 'oscillate' for a in prog)
        hold_op = next((a for a in prog if a['name'] == 'hold'), hold(1.0))
        return [
            lead_face,
            op('pose', joints=leg_joints(leg), angles_deg=[-48.0, 46.0, 18.0], reference='absolute', speed_pct=65),
            *([op('oscillate', joint=f'{leg}_shoulder', amplitude_deg=18, cycles=2, speed_pct=75)] if has_osc else [hold_op]),
            return_pose,
            face('sit'),
        ]
    if curriculum_family == 'high_five':
        return [
            lead_face,
            op('pose', joints=leg_joints(leg), angles_deg=[-42.0, 52.0, 26.0], reference='absolute', speed_pct=75),
            hold(0.75),
            return_pose,
            face('sit'),
        ]
    if curriculum_family == 'fist_bump':
        return [
            lead_face,
            op('pose', joints=leg_joints(leg), angles_deg=[-16.0, 42.0, 24.0], reference='absolute', speed_pct=75),
            op('move', joint=f'{leg}_crank', angle_deg=12.0, reference='current', speed_pct=85),
            hold(0.5),
            return_pose,
            face('sit'),
        ]
    # beckon_come_here
    return [
        lead_face,
        op('pose', joints=leg_joints(leg), angles_deg=[-22.0, 40.0, 18.0], reference='absolute', speed_pct=70),
        op('oscillate', joint=f'{leg}_crank', amplitude_deg=14, cycles=3, speed_pct=75),
        return_pose,
        face('sit'),
    ]


def adapt_program_for_start_pose(
    request: str,
    program: list[dict],
    curriculum_family: str,
    start_pose: str,
    obs: dict | None,
) -> list[dict]:
    full_program = copy.deepcopy(list(program))
    if obs is None:
        return full_program
    if start_pose == 'stand':
        return full_program
    first_motion = next((a for a in full_program if a['name'] not in ('face', 'hold')), None)
    if first_motion is None or first_motion['name'] in ('stand', 'stop'):
        return full_program
    already_stands = (
        first_motion['name'] == 'pose'
        and first_motion['arguments'].get('joints') == list(JOINTS)
        and first_motion['arguments'].get('angles_deg') == list(STAND_ANGLES)
    )
    if curriculum_family == 'posture_transition_chains':
        if not already_stands:
            insert_at = 1 if full_program and full_program[0]['name'] == 'face' else 0
            full_program.insert(insert_at, stand_pose(speed_pct=65))
        return full_program
    if curriculum_family in STATEFUL_OR_EXPLICIT_END_FAMILIES:
        return full_program

    # When starting from a crooked/splayed standing posture, square up cleanly to Stand
    # and finish in nominal Stand rather than returning to the crooked splay or confusing
    # splayed shoulders with LAY_DOWN_ANGLES!
    if start_pose == 'splayed_stand':
        if not already_stands:
            insert_at = 1 if full_program and full_program[0]['name'] == 'face' else 0
            full_program.insert(insert_at, stand_pose(speed_pct=65))
        return full_program

    low = request.lower()
    explicit_stand_ending = any(
        p in low for p in ('finish standing', 'return to stand', 'return to standing', 'end standing', 'back on your feet')
    )
    if explicit_stand_ending:
        if not already_stands:
            insert_at = 1 if full_program and full_program[0]['name'] == 'face' else 0
            full_program.insert(insert_at, stand_pose(speed_pct=65))
        return full_program

    # Seated-native front-arm gestures when starting from an intentional sit stay seated and return
    # to canonical SIT_ANGLES (never echoing noisy/splayed observation angles).
    if start_pose == 'sit' and not explicit_stand_ending:
        sit_return = op('pose', joints=list(JOINTS), angles_deg=list(SIT_ANGLES), reference='absolute', speed_pct=60)
        if _starts_with_sit_brace_enter(full_program) and _ends_with_sit_brace_exit(full_program):
            core = full_program[6:-7]
            if core:
                return [full_program[0], *core, sit_return, face('sit')]
        if curriculum_family in SEATED_FRONT_PAW_FAMILIES and not _starts_with_sit_brace_enter(full_program):
            return _seated_front_paw_adaptation(curriculum_family, full_program, list(SIT_ANGLES))

    # Whole-body transient actions (stretch, pushups, dance, bow, walks, rear-leg lifts, or starting from
    # splayed_stand/crouch/rest/lay_down) square up cleanly to Stand and finish in canonical Stand —
    # never echoing crooked starting joint angles back at the end of the program.
    if not already_stands:
        insert_at = 1 if full_program and full_program[0]['name'] == 'face' else 0
        full_program.insert(insert_at, stand_pose(speed_pct=65))
    return full_program


def make_entry(request: str, program: list[dict], curriculum_family: str, *,
               with_observation: str | None = None, seed: int = 0, split: str = 'train',
               wire_format: str = COMPACT_FORMAT):
    start_pose = with_observation or 'stand'
    obs = synthetic_observation(with_observation, seed=max(1, seed)) if with_observation else None
    full_program = adapt_program_for_start_pose(request, program, curriculum_family, start_pose, obs)
    answers = validate_program(full_program, start_pose, obs=obs)
    if obs is not None:
        query_obj = model_query(enrich({
            'request': request, 'observation': obs, 'event': None, 'history': []
        }), ENCODING, wire_format=wire_format)
    else:
        query_obj = {'request': request}
    query = compact(query_obj)
    digest = hashlib.sha256(compact([curriculum_family, query, answers]).encode()).hexdigest()
    return {
        'id': digest[:16],
        'family': f'freestyle_{curriculum_family}',
        'curriculum_family': curriculum_family,
        'title': request,
        'query': query,
        'answers': answers,
        'split': split,
        'source_id': f'freestyle-curriculum:{curriculum_family}:{digest[:16]}',
        'source_hash': digest,
        'synthetic': True,
        'physical_qualification': False,
        'qualification_basis': 'v2_four_bar_ik_fk_and_operating_bounds_verified_not_physical_trial',
        'teacher': 'V2 twelve-servo compositional Freestyle curriculum',
    }


# ---------------------------------------------------------------------------
# Pillar 1: Limb, Side, and Joint Mastery (16 families)
# ---------------------------------------------------------------------------

def prog_raise_hand(side: str = 'right', mode: str = 'standing', speed: int = 70, hold_s: float = 0.8):
    if side == 'both':
        brace_spd = min(85, max(35, speed))
        return [
            face('excited'),
            *sit_brace_enter(brace_spd),
            op('pose', joints=front_joints(),
               angles_deg=[-52.0, 42.0, 16.0, -52.0, 42.0, 16.0],
               reference='absolute', speed_pct=brace_spd),
            hold(hold_s),
            *sit_brace_exit(brace_spd),
            face('stand'),
        ]
    if mode != 'seated':
        return prog_standing_hand(side, 'lift', hold_s, speed)
    leg = f'front_{side}'
    brace_spd = min(85, max(35, speed))
    return [
        face('happy'),
        *sit_brace_enter(brace_spd),
        op('pose', joints=leg_joints(leg),
           angles_deg=[-56.0, 48.0, 18.0], reference='absolute', speed_pct=speed),
        hold(hold_s),
        op('pose', joints=leg_joints(leg),
           angles_deg=[-26.0, 12.0, -34.0], reference='absolute', speed_pct=speed),
        *sit_brace_exit(brace_spd),
        face('stand'),
    ]


def prog_wave_hand(side: str = 'right', cycles: int = 3, speed: int = 75, quick: bool = True):
    if side == 'both':
        brace_spd = min(85, max(35, speed))
        wave_spd = min(95, max(40, speed + 5))
        return [
            face('wave'),
            *sit_brace_enter(brace_spd),
            op('pose', joints=front_joints(),
               angles_deg=[-48.0, 44.0, 18.0, -48.0, 44.0, 18.0],
               reference='absolute', speed_pct=brace_spd),
            *[a for _ in range(cycles) for a in (
                op('pose', joints=['front_left_shoulder', 'front_right_shoulder'],
                   angles_deg=[-68.0, -28.0], reference='absolute', speed_pct=wave_spd),
                op('pose', joints=['front_left_shoulder', 'front_right_shoulder'],
                   angles_deg=[-28.0, -68.0], reference='absolute', speed_pct=wave_spd),
            )],
            *sit_brace_exit(brace_spd),
            face('stand'),
        ]
    leg = f'front_{side}'
    sign = 1 if side == 'left' else -1
    if quick:
        shift_in, shift_out = weight_shift_for(leg, speed)
        return [
            face('wave'),
            shift_in,
            op('feet', legs=[leg], offsets_mm=[[20, sign * 20, 52]], speed_pct=speed),
            op('oscillate', joint=f'{leg}_shoulder', amplitude_deg=24, cycles=cycles, speed_pct=speed),
            op('feet', legs=[leg], offsets_mm=[[-20, -sign * 20, -52]], speed_pct=speed),
            shift_out,
            face('stand'),
        ]
    brace_spd = min(85, max(35, speed))
    return [
        face('wave'),
        *sit_brace_enter(brace_spd),
        op('pose', joints=leg_joints(leg), angles_deg=[-54.0, -16.0, -38.0], reference='absolute', speed_pct=brace_spd),
        op('pose', joints=leg_joints(leg), angles_deg=[-55.0, 46.0, 14.0], reference='absolute', speed_pct=speed),
        op('oscillate', joint=f'{leg}_shoulder', amplitude_deg=32, cycles=cycles, speed_pct=speed),
        op('pose', joints=leg_joints(leg), angles_deg=[-54.0, -16.0, -38.0], reference='absolute', speed_pct=brace_spd),
        *sit_brace_exit(brace_spd),
        face('stand'),
    ]


def prog_point(side: str = 'right', direction: str = 'forward', speed: int = 65):
    leg = f'front_{side}'
    sign = 1 if side == 'left' else -1
    yaw = 8 * sign if direction == 'side' else (-6 * sign if direction == 'across' else 0)
    sh = -58.0 if direction == 'side' else (16.0 if direction == 'across' else -14.0)
    return [
        face('point'),
        *sit_brace_enter(speed),
        op('pose', joints=leg_joints(leg),
           angles_deg=[sh, 46.0, 28.0], reference='absolute', speed_pct=speed),
        *([] if yaw == 0 else [op('move', joint=f'{leg}_shoulder', angle_deg=yaw, reference='current', speed_pct=speed)]),
        hold(0.9),
        *sit_brace_exit(speed),
        face('stand'),
    ]


def prog_salute(side: str = 'right', cycles: int = 1, speed: int = 70):
    leg = f'front_{side}'
    return [
        face('listening'),
        *sit_brace_enter(speed),
        *[a for _ in range(cycles) for a in (
            op('pose', joints=leg_joints(leg),
               angles_deg=[-48.0, 48.0, 22.0], reference='absolute', speed_pct=speed),
            hold(0.65),
            op('pose', joints=leg_joints(leg),
               angles_deg=[-26.0, 12.0, -34.0], reference='absolute', speed_pct=speed),
        )],
        *sit_brace_exit(speed),
        face('stand'),
    ]


def prog_tap_paw(leg: str = 'front_right', cycles: int = 3, speed: int = 75):
    shift_in, shift_out = weight_shift_for(leg, speed)
    dx = 14 if leg.startswith('front_') else 18
    dz = 22 if leg.startswith('front_') else 16
    return [
        face('number_one' if cycles == 1 else ('number_two' if cycles == 2 else 'happy')),
        shift_in,
        *[a for _ in range(cycles) for a in (
            op('feet', legs=[leg], offsets_mm=[[dx, 0, dz]], speed_pct=speed),
            op('feet', legs=[leg], offsets_mm=[[-dx, 0, -dz]], speed_pct=min(100, speed + 10)),
        )],
        shift_out,
        face('stand'),
    ]


def prog_hand_circle(side: str = 'right', cycles: int = 2, speed: int = 75):
    leg = f'front_{side}'
    sign = 1 if side == 'left' else -1
    shift_in, shift_out = weight_shift_for(leg, speed)
    pts = [[18, sign * 16, 36]]
    for i in range(1, 8 * cycles + 1):
        theta = 2 * math.pi * i / 8
        pts.append([
            round(18 + 10 * math.sin(theta), 2),
            round(sign * (16 + 10 * (1 - math.cos(theta))), 2),
            round(36 + 10 * math.sin(theta), 2),
        ])
    pts.append([0, 0, 0])
    return [
        face('curious'),
        shift_in,
        *foot_Waypoints(leg, pts, speed_pct=speed),
        shift_out,
        face('stand'),
    ]


def prog_beckon(side: str = 'right', cycles: int = 3, speed: int = 70):
    leg = f'front_{side}'
    sign = 1 if side == 'left' else -1
    shift_in, shift_out = weight_shift_for(leg, speed)
    return [
        face('happy'),
        shift_in,
        op('feet', legs=[leg], offsets_mm=[[26, sign * 12, 34]], speed_pct=speed),
        *[a for _ in range(cycles) for a in (
            op('feet', legs=[leg], offsets_mm=[[-16, 0, 14]], speed_pct=speed),
            op('feet', legs=[leg], offsets_mm=[[16, 0, -14]], speed_pct=speed),
        )],
        op('feet', legs=[leg], offsets_mm=[[-26, -sign * 12, -34]], speed_pct=speed),
        shift_out,
        face('stand'),
    ]


def prog_high_five(side: str = 'right', speed: int = 75):
    if side == 'both':
        return [
            face('celebrate'),
            *sit_brace_enter(speed),
            op('pose', joints=front_joints(),
               angles_deg=[-42.0, 52.0, 26.0, -42.0, 52.0, 26.0], reference='absolute', speed_pct=speed),
            hold(0.8),
            *sit_brace_exit(speed),
            face('stand'),
        ]
    leg = f'front_{side}'
    sign = 1 if side == 'left' else -1
    shift_in, _ = weight_shift_for(leg, speed)
    return [
        face('excited'),
        shift_in,
        op('feet', legs=[leg], offsets_mm=[[22, sign * 16, 48]], speed_pct=speed),
        op('pose', joints=leg_joints(leg), angles_deg=[-36.0, 52.0, 26.0], reference='absolute', speed_pct=min(100, speed + 10)),
        hold(0.75),
        stand_pose(speed_pct=speed),
        face('stand'),
    ]


def prog_fist_bump(side: str = 'right', speed: int = 75):
    leg = f'front_{side}'
    sign = 1 if side == 'left' else -1
    shift_in, shift_out = weight_shift_for(leg, speed)
    return [
        face('happy'),
        shift_in,
        op('feet', legs=[leg], offsets_mm=[[14, sign * 10, 36]], speed_pct=speed),
        op('feet', legs=[leg], offsets_mm=[[20, 0, 4]], speed_pct=min(100, speed + 15)),
        hold(0.55),
        op('feet', legs=[leg], offsets_mm=[[-10, 0, 6]], speed_pct=85),
        op('feet', legs=[leg], offsets_mm=[[-24, -sign * 10, -46]], speed_pct=speed),
        shift_out,
        face('stand'),
    ]


def prog_shake_hands(side: str = 'right', cycles: int = 3, speed: int = 65):
    leg = f'front_{side}'
    sign = 1 if side == 'left' else -1
    return [
        face('happy'),
        *sit_brace_enter(speed),
        op('pose', joints=leg_joints(leg),
           angles_deg=[-16.0, 38.0, 22.0], reference='absolute', speed_pct=speed),
        hold(0.35),
        *[a for _ in range(cycles) for a in (
            op('move', joint=f'{leg}_crank', angle_deg=12.0, reference='current', speed_pct=speed),
            op('move', joint=f'{leg}_crank', angle_deg=-12.0, reference='current', speed_pct=speed),
        )],
        *sit_brace_exit(speed),
        face('stand'),
    ]


def prog_clapping(cycles: int = 4, speed: int = 80):
    return [
        face('celebrate'),
        *sit_brace_enter(speed - 10),
        op('pose', joints=front_joints(),
           angles_deg=[-34.0, 32.0, 18.0, -34.0, 32.0, 18.0], reference='absolute', speed_pct=speed),
        *[a for _ in range(cycles) for a in (
            op('pose', joints=['front_left_shoulder', 'front_right_shoulder'],
               angles_deg=[18.0, 18.0], reference='absolute', speed_pct=min(100, speed + 10)),
            op('pose', joints=['front_left_shoulder', 'front_right_shoulder'],
               angles_deg=[-36.0, -36.0], reference='absolute', speed_pct=speed),
        )],
        *sit_brace_exit(speed - 10),
        face('stand'),
    ]


def prog_rear_kick(side: str = 'right', cycles: int = 2, speed: int = 75):
    if side == 'both_alt':
        return [
            face('excited'),
            *prog_rear_kick('right', cycles=1, speed=speed)[1:-1],
            *prog_rear_kick('left', cycles=1, speed=speed)[1:-1],
            face('stand'),
        ]
    leg = f'rear_{side}'
    shift_in, shift_out = weight_shift_for(leg, speed)
    return [
        face('excited'),
        shift_in,
        *[a for _ in range(cycles) for a in (
            op('pose', joints=leg_joints(leg), angles_deg=[-26.0, -14.0, -44.0], reference='absolute', speed_pct=min(100, speed + 10)),
            op('pose', joints=leg_joints(leg), angles_deg=[0.0, -5.46, -62.08], reference='absolute', speed_pct=speed),
        )],
        shift_out,
        face('stand'),
    ]


def prog_scratch_ear(side: str = 'right', cycles: int = 4, speed: int = 80):
    leg = f'rear_{side}'
    roll = -2.5 if side == 'right' else 2.5
    shift_in, shift_out = weight_shift_for(leg, speed - 10)
    sign = 1 if side == 'left' else -1
    return [
        face('happy'),
        shift_in,
        op('body', translation_mm=[0, 0, 2], rotation_deg=[roll, 1.5, 0], legs=[], foot_offsets_mm=[], speed_pct=65),
        op('feet', legs=[leg], offsets_mm=[[18, sign * 16, 40]], speed_pct=speed),
        op('oscillate', joint=f'{leg}_crank', amplitude_deg=14, cycles=cycles, speed_pct=min(100, speed + 10)),
        op('feet', legs=[leg], offsets_mm=[[-18, -sign * 16, -40]], speed_pct=speed),
        op('body', translation_mm=[0, 0, -2], rotation_deg=[-roll, -1.5, 0], legs=[], foot_offsets_mm=[], speed_pct=65),
        shift_out,
        face('stand'),
    ]


def prog_swat_fly(side: str = 'right', cycles: int = 3, speed: int = 85):
    leg = f'front_{side}'
    sign = 1 if side == 'left' else -1
    shift_in, shift_out = weight_shift_for(leg, speed - 15)
    return [
        face('curious'),
        shift_in,
        op('feet', legs=[leg], offsets_mm=[[16, sign * 8, 46]], speed_pct=speed),
        *[a for _ in range(cycles) for a in (
            op('feet', legs=[leg], offsets_mm=[[8, sign * 6, 8]], speed_pct=min(100, speed + 10)),
            op('feet', legs=[leg], offsets_mm=[[-8, -sign * 6, -8]], speed_pct=speed),
        )],
        op('feet', legs=[leg], offsets_mm=[[-16, -sign * 8, -46]], speed_pct=speed - 10),
        shift_out,
        face('stand'),
    ]


def prog_cross_reach(side: str = 'right', speed: int = 65):
    leg = f'front_{side}'
    shift_in, shift_out = weight_shift_for(leg, speed)
    return [
        face('stretch'),
        shift_in,
        op('pose', joints=leg_joints(leg), angles_deg=[18.0, 46.0, 22.0], reference='absolute', speed_pct=speed),
        hold(0.6),
        op('pose', joints=leg_joints(leg), angles_deg=[-5.87, 10.58, -60.25], reference='absolute', speed_pct=speed),
        shift_out,
        face('stand'),
    ]


def prog_lift_leg(leg: str = 'front_right', height: str = 'normal', hold_s: float = 1.0, speed: int = 65):
    """Balanced quadruped single-leg lift from standing (supports all 4 legs)."""
    shift_in, shift_out = weight_shift_for(leg, speed)
    sign = 1 if leg.endswith('_left') else -1
    is_front = leg.startswith('front_')
    dx = 16 if is_front else (28 if height == 'high' else 24)
    dy = sign * (14 if (height == 'high' and is_front) else 10)
    dz = (56 if height == 'high' else 44) if is_front else (38 if height == 'high' else 30)
    return [
        face('happy'),
        shift_in,
        op('feet', legs=[leg], offsets_mm=[[dx, dy, dz]], speed_pct=speed),
        hold(hold_s),
        op('feet', legs=[leg], offsets_mm=[[-dx, -dy, -dz]], speed_pct=speed),
        shift_out,
        face('stand'),
    ]


def prog_standing_hand(side: str = 'right', mode: str = 'lift', hold_s: float = 1.0, speed: int = 65):
    """Standing three-leg balanced front hand/paw lift, forward reach, or air wiggle."""
    leg = f'front_{side}'
    sign = 1 if side == 'left' else -1
    shift_in, shift_out = weight_shift_for(leg, speed)
    if mode == 'reach':
        dx, dy, dz = 32, sign * 10, 44
        return [
            face('happy'),
            shift_in,
            op('feet', legs=[leg], offsets_mm=[[dx, dy, dz]], speed_pct=speed),
            hold(hold_s),
            op('feet', legs=[leg], offsets_mm=[[-dx, -dy, -dz]], speed_pct=speed),
            shift_out,
            face('stand'),
        ]
    if mode == 'wiggle':
        dx, dy, dz = 20, sign * 16, 54
        return [
            face('excited'),
            shift_in,
            op('feet', legs=[leg], offsets_mm=[[dx, dy, dz]], speed_pct=speed),
            op('oscillate', joint=f'{leg}_crank', amplitude_deg=14, cycles=3, speed_pct=min(100, speed + 15)),
            op('feet', legs=[leg], offsets_mm=[[-dx, -dy, -dz]], speed_pct=speed),
            shift_out,
            face('stand'),
        ]
    dx, dy, dz = 20, sign * 16, 56
    return [
        face('happy'),
        shift_in,
        op('feet', legs=[leg], offsets_mm=[[dx, dy, dz]], speed_pct=speed),
        hold(hold_s),
        op('feet', legs=[leg], offsets_mm=[[-dx, -dy, -dz]], speed_pct=speed),
        shift_out,
        face('stand'),
    ]


def prog_leg_stretch_shake(leg: str = 'front_right', kind: str = 'stretch', speed: int = 65):
    """Single-leg forward/backward stretch or lifted leg shake."""
    shift_in, shift_out = weight_shift_for(leg, speed)
    sign = 1 if leg.endswith('_left') else -1
    is_front = leg.startswith('front_')
    if kind == 'shake':
        dx = 16 if is_front else 24
        dy = sign * 10
        dz = 44 if is_front else 30
        return [
            face('excited'),
            shift_in,
            op('feet', legs=[leg], offsets_mm=[[dx, dy, dz]], speed_pct=speed),
            op('oscillate', joint=f'{leg}_crank', amplitude_deg=14, cycles=3, speed_pct=min(100, speed + 15)),
            op('feet', legs=[leg], offsets_mm=[[-dx, -dy, -dz]], speed_pct=speed),
            shift_out,
            face('stand'),
        ]
    if is_front:
        return [
            face('stretch'),
            shift_in,
            op('feet', legs=[leg], offsets_mm=[[32, sign * 8, 34]], speed_pct=speed),
            hold(0.9),
            op('feet', legs=[leg], offsets_mm=[[-32, -sign * 8, -34]], speed_pct=speed),
            shift_out,
            face('stand'),
        ]
    return [
        face('stretch'),
        shift_in,
        op('pose', joints=leg_joints(leg), angles_deg=[-26.0, -14.0, -46.0], reference='absolute', speed_pct=speed),
        hold(0.9),
        op('pose', joints=leg_joints(leg), angles_deg=[0.0, -5.46, -62.08], reference='absolute', speed_pct=speed),
        shift_out,
        face('stand'),
    ]


def prog_both_hands_gesture(kind: str = 'reach', cycles: int = 3, speed: int = 70):
    """Seated braced two-hand reach, wide spread, or jazz-hands wiggle."""
    if kind == 'wide':
        return [
            face('excited'),
            *sit_brace_enter(speed),
            op('pose', joints=front_joints(), angles_deg=[-72.0, 42.0, 18.0, -72.0, 42.0, 18.0], reference='absolute', speed_pct=speed),
            hold(0.9),
            *sit_brace_exit(speed),
            face('stand'),
        ]
    if kind == 'jazz':
        return [
            face('celebrate'),
            *sit_brace_enter(speed),
            op('pose', joints=front_joints(), angles_deg=[-54.0, 44.0, 14.0, -54.0, 44.0, 14.0], reference='absolute', speed_pct=speed),
            op('oscillate', joint='front_left_shoulder', amplitude_deg=18, cycles=cycles, speed_pct=min(100, speed + 15)),
            op('oscillate', joint='front_right_shoulder', amplitude_deg=18, cycles=cycles, speed_pct=min(100, speed + 15)),
            *sit_brace_exit(speed),
            face('stand'),
        ]
    return [
        face('happy'),
        *sit_brace_enter(speed),
        op('pose', joints=front_joints(), angles_deg=[-16.0, 44.0, 22.0, -16.0, 44.0, 22.0], reference='absolute', speed_pct=speed),
        hold(0.9),
        *sit_brace_exit(speed),
        face('stand'),
    ]


def prog_alternate_limbs(legs_seq: tuple[str, ...], hold_s: float = 0.4, speed: int = 70):
    """Sequential single-limb lifts across a requested leg/hand ordering."""
    seq = [face('happy')]
    for leg in legs_seq:
        seq.extend(prog_lift_leg(leg, height='normal', hold_s=hold_s, speed=speed)[1:-1])
    seq.append(face('stand'))
    return seq


# ---------------------------------------------------------------------------
# Pillar 2: Body Attitude, Gaze, Postures, and Emotional Reactions (12 families)
# ---------------------------------------------------------------------------

def prog_look(direction: str = 'up', speed: int = 55, hold_s: float = 0.8):
    if direction == 'up':
        rot = [0, -6, 0]; expr = 'curious'
    elif direction == 'down':
        rot = [0, 7, 0]; expr = 'curious'
    elif direction == 'left':
        rot = [0, 0, 9]; expr = 'turn_left_90'
    elif direction == 'right':
        rot = [0, 0, -9]; expr = 'turn_right_90'
    elif direction == 'scan':
        return [
            face('listening'),
            op('body', translation_mm=[0, 0, 2.5], rotation_deg=[0, -0.5, 8], legs=[], foot_offsets_mm=[], speed_pct=speed),
            hold(0.55),
            op('body', translation_mm=[0, 0, 0], rotation_deg=[0, 0, -16], legs=[], foot_offsets_mm=[], speed_pct=speed),
            hold(0.55),
            op('body', translation_mm=[0, 0, -2.5], rotation_deg=[0, 0.5, 8], legs=[], foot_offsets_mm=[], speed_pct=speed),
            face('stand'),
        ]
    else:
        raise ValueError(direction)
    return [
        face(expr),
        op('body', translation_mm=[0, 0, 3], rotation_deg=rot, legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=2),
        hold(hold_s),
        op('body', translation_mm=[0, 0, -3], rotation_deg=[-v for v in rot], legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=2),
        face('stand'),
    ]


def prog_head_tilt(side: str = 'right', cycles: int = 1, speed: int = 55):
    roll = 5 if side == 'right' else -5
    if side == 'both':
        return [
            face('confused'),
            *[a for _ in range(cycles) for a in (
                op('body', translation_mm=[2, 0, 2], rotation_deg=[5, -1.5, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
                hold(0.45),
                op('body', translation_mm=[0, 0, 0], rotation_deg=[-10, 0, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
                hold(0.45),
                op('body', translation_mm=[-2, 0, -2], rotation_deg=[5, 1.5, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
            )],
            face('stand'),
        ]
    return [
        face('curious'),
        op('body', translation_mm=[2, 0, 2], rotation_deg=[roll, -1.5, 0], legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=2),
        hold(0.85),
        op('body', translation_mm=[-2, 0, -2], rotation_deg=[-roll, 1.5, 0], legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=2),
        face('stand'),
    ]


def prog_peek_corner(side: str = 'right', speed: int = 60):
    dy = -6 if side == 'right' else 6
    yaw = -4 if side == 'right' else 4
    roll = 2 if side == 'right' else -2
    return [
        face('curious'),
        op('body', translation_mm=[1, 0, -2], rotation_deg=[0, 0, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
        op('body', translation_mm=[1, dy, 3], rotation_deg=[roll, -1, yaw], legs=[], foot_offsets_mm=[], speed_pct=speed - 10),
        hold(0.8),
        face('surprised'),
        op('body', translation_mm=[-2, -dy, -1], rotation_deg=[-roll, 1, -yaw], legs=[], foot_offsets_mm=[], speed_pct=min(100, speed + 25)),
        face('stand'),
    ]


def prog_lean_attitude(kind: str = 'forward', speed: int = 60):
    if kind == 'forward':
        t, r, expr = [12, 0, 0], [0, 4, 0], 'listening'
    elif kind == 'back':
        t, r, expr = [-16, 0, 0], [0, -5, 0], 'surprised'
    elif kind == 'side_to_side':
        return [
            face('happy'),
            op('body', translation_mm=[0, 11, 3], rotation_deg=[-3.5, 0, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
            hold(0.4),
            op('body', translation_mm=[0, -22, 0], rotation_deg=[7, 0, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
            hold(0.4),
            op('body', translation_mm=[0, 11, -3], rotation_deg=[-3.5, 0, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
            face('stand'),
        ]
    else:
        raise ValueError(kind)
    return [
        face(expr),
        op('body', translation_mm=t, rotation_deg=r, legs=[], foot_offsets_mm=[], speed_pct=speed),
        hold(0.75),
        op('body', translation_mm=[-v for v in t], rotation_deg=[-v for v in r], legs=[], foot_offsets_mm=[], speed_pct=speed),
        face('stand'),
    ]


def prog_tiptoe_tall(speed: int = 55):
    return [
        face('excited'),
        op('body', translation_mm=[0, 0, 10], rotation_deg=[0, -1.5, 0], legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=3),
        hold(1.0),
        op('body', translation_mm=[0, 0, -10], rotation_deg=[0, 1.5, 0], legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=3),
        face('stand'),
    ]


def prog_sneak_prowl(speed: int = 35):
    return [
        face('curious'),
        op('body', translation_mm=[-3, 0, -6], rotation_deg=[0, 3, 0], legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=2),
        op('body', translation_mm=[0, 6, 0], rotation_deg=[-1.5, 0, 6], legs=[], foot_offsets_mm=[], speed_pct=speed),
        hold(0.45),
        op('body', translation_mm=[0, -12, 0], rotation_deg=[3, 0, -12], legs=[], foot_offsets_mm=[], speed_pct=speed),
        hold(0.45),
        op('body', translation_mm=[3, 6, 6], rotation_deg=[-1.5, -3, 6], legs=[], foot_offsets_mm=[], speed_pct=min(85, speed + 20), taper_deg=2),
        face('stand'),
    ]


def prog_full_body_stretch(speed: int = 50, hold_s: float = 1.5):
    """Minimal 3-motion two-stage front-arm stretch along the desk plane, hold, and glide back to stand."""
    return [
        face('stretch'),
        op(
            'pose',
            joints=list(JOINTS),
            angles_deg=[0.0, -18.0, -42.0, 0.0, -18.0, -42.0, 0.0, 48.0, 32.0, 0.0, 48.0, 32.0],
            reference='absolute',
            speed_pct=speed,
        ),
        hold(hold_s),
        op(
            'pose',
            joints=front_joints(),
            angles_deg=[0.0, 126.0, 16.0, 0.0, 126.0, 16.0],
            reference='absolute',
            speed_pct=max(20, speed - 5),
        ),
        hold(hold_s),
        stand_pose(speed_pct=speed),
        face('stand'),
    ]


def prog_yes_no(kind: str = 'yes', cycles: int = 3, speed: int = 75):
    if kind == 'yes':
        return [
            face('nod'),
            *[a for _ in range(cycles) for a in (
                op('body', translation_mm=[0, 0, -2], rotation_deg=[0, 7, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
                op('body', translation_mm=[0, 0, 2], rotation_deg=[0, -7, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
            )],
            face('stand'),
        ]
    return [
        face('angry' if speed >= 85 else 'confused'),
        op('body', translation_mm=[0, 0, 3], rotation_deg=[0, 0, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
        *[a for _ in range(cycles) for a in (
            op('body', translation_mm=[0, 0, 0], rotation_deg=[0, 0, 8], legs=[], foot_offsets_mm=[], speed_pct=speed),
            op('body', translation_mm=[0, 0, 0], rotation_deg=[0, 0, -16], legs=[], foot_offsets_mm=[], speed_pct=speed),
            op('body', translation_mm=[0, 0, 0], rotation_deg=[0, 0, 8], legs=[], foot_offsets_mm=[], speed_pct=speed),
        )],
        op('body', translation_mm=[0, 0, -3], rotation_deg=[0, 0, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
        face('stand'),
    ]


def prog_shiver_cold(cycles: int = 4, speed: int = 90):
    return [
        face('sad'),
        op('body', translation_mm=[-4, 0, -6], rotation_deg=[0, 2, 0], legs=[], foot_offsets_mm=[], speed_pct=60),
        *[a for _ in range(cycles) for a in (
            op('body', translation_mm=[0, 3, 0], rotation_deg=[2, 0, 2], legs=[], foot_offsets_mm=[], speed_pct=speed),
            op('body', translation_mm=[0, -6, 0], rotation_deg=[-4, 0, -4], legs=[], foot_offsets_mm=[], speed_pct=speed),
            op('body', translation_mm=[0, 3, 0], rotation_deg=[2, 0, 2], legs=[], foot_offsets_mm=[], speed_pct=speed),
        )],
        op('body', translation_mm=[4, 0, 6], rotation_deg=[0, -2, 0], legs=[], foot_offsets_mm=[], speed_pct=55),
        face('stand'),
    ]


def prog_laugh_giggle(cycles: int = 4, speed: int = 85):
    return [
        face('excited'),
        op('body', translation_mm=[-4, 0, 2], rotation_deg=[0, -3, 0], legs=[], foot_offsets_mm=[], speed_pct=70),
        *[a for _ in range(cycles) for a in (
            op('body', translation_mm=[0, 0, -7], rotation_deg=[0, 5, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
            op('body', translation_mm=[0, 0, 7], rotation_deg=[0, -5, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
        )],
        op('body', translation_mm=[4, 0, -2], rotation_deg=[0, 3, 0], legs=[], foot_offsets_mm=[], speed_pct=65),
        face('happy'),
    ]


def prog_sigh_slump(speed: int = 35):
    return [
        face('sleepy'),
        op('body', translation_mm=[0, 0, 8], rotation_deg=[0, -3, 0], legs=[], foot_offsets_mm=[], speed_pct=45, taper_deg=3),
        hold(0.5),
        face('bored'),
        op('body', translation_mm=[-6, 0, -14], rotation_deg=[0, 6, 0], legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=4),
        hold(1.1),
        op('body', translation_mm=[6, 0, 6], rotation_deg=[0, -3, 0], legs=[], foot_offsets_mm=[], speed_pct=50, taper_deg=2),
        face('stand'),
    ]


# ---------------------------------------------------------------------------
# Pillar 3: Locomotion and Expressive Choreography (10 families)
# ---------------------------------------------------------------------------

def prog_walk(command: str = 'walk', cycles: int = 4, speed: int = 70, expr: str = 'walk'):
    return [face(expr), op('gait', command=command, speed_pct=speed, cycles=cycles), face('stand')]


def prog_pace_patrol(kind: str = 'pace', speed: int = 70):
    if kind == 'square':
        return [
            face('walk'),
            *[a for _ in range(4) for a in (
                op('gait', command='walk', speed_pct=speed, cycles=3),
                op('gait', command='left', speed_pct=speed, cycles=3),
            )],
            op('stand'),
            face('stand'),
        ]
    return [
        face('thinking'),
        op('gait', command='walk', speed_pct=speed, cycles=4),
        op('gait', command='left', speed_pct=speed, cycles=4),
        op('gait', command='walk', speed_pct=speed, cycles=4),
        op('gait', command='right', speed_pct=speed, cycles=4),
        op('stand'),
        face('stand'),
    ]


def prog_walk_and_greet(ending: str = 'wave', speed: int = 70):
    tail = prog_wave_hand('right', cycles=2, speed=70, quick=True) if ending == 'wave' else [
        face('bow'),
        op('body', translation_mm=[-8, 0, -8], rotation_deg=[0, 12, 0], legs=[], foot_offsets_mm=[], speed_pct=60, taper_deg=3),
        hold(0.8),
        op('body', translation_mm=[8, 0, 8], rotation_deg=[0, -12, 0], legs=[], foot_offsets_mm=[], speed_pct=60, taper_deg=3),
        face('stand'),
    ]
    return [
        face('walk'),
        op('gait', command='walk', speed_pct=speed, cycles=4),
        stand_pose(speed_pct=65),
        *tail,
    ]


def prog_happy_zoomies(kind: str = 'zoomies'):
    if kind == 'tippy_taps':
        pairs = [['front_left', 'rear_right'], ['front_right', 'rear_left']]
        return [
            face('excited'),
            *[a for _ in range(4) for pair in pairs for a in (
                op('feet', legs=pair, offsets_mm=[[10, 0, 16], [10, 0, 16]], speed_pct=95),
                op('feet', legs=pair, offsets_mm=[[-10, 0, -16], [-10, 0, -16]], speed_pct=95),
            )],
            face('happy'),
        ]
    return [
        face('excited'),
        op('gait', command='run', speed_pct=95, cycles=5),
        op('gait', command='left', speed_pct=90, cycles=6),
        op('gait', command='run', speed_pct=95, cycles=4),
        op('stand'),
        face('celebrate'),
        hold(0.5),
        face('stand'),
    ]


def prog_moonwalk(cycles: int = 3, speed: int = 75):
    pairs = [['front_left', 'rear_right'], ['front_right', 'rear_left']]
    steps = []
    for _ in range(cycles):
        for pair in pairs:
            steps.extend([
                op('body', translation_mm=[-8, 0, 0], rotation_deg=[0, 2, 0], legs=[], foot_offsets_mm=[], speed_pct=speed - 10),
                op('feet', legs=pair, offsets_mm=[[12, 0, 14], [12, 0, 14]], speed_pct=speed + 10),
                op('feet', legs=pair, offsets_mm=[[-12, 0, -14], [-12, 0, -14]], speed_pct=speed),
                op('body', translation_mm=[8, 0, 0], rotation_deg=[0, -2, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
            ])
    return [face('dance'), *steps, stand_pose(speed_pct=65), face('stand')]


def prog_salsa_dance(cycles: int = 3, speed: int = 80):
    steps = [face('salsa')]
    for _ in range(cycles):
        steps.extend([
            op('body', translation_mm=[2, 7, -2], rotation_deg=[-2.5, 0, 4], legs=[], foot_offsets_mm=[], speed_pct=speed),
            op('feet', legs=['front_right'], offsets_mm=[[12, 0, 15]], speed_pct=speed + 10),
            op('feet', legs=['front_right'], offsets_mm=[[-12, 0, -15]], speed_pct=speed + 10),
            op('body', translation_mm=[-4, -14, 0], rotation_deg=[5, 0, -8], legs=[], foot_offsets_mm=[], speed_pct=speed),
            op('feet', legs=['front_left'], offsets_mm=[[12, 0, 15]], speed_pct=speed + 10),
            op('feet', legs=['front_left'], offsets_mm=[[-12, 0, -15]], speed_pct=speed + 10),
            op('body', translation_mm=[2, 7, 2], rotation_deg=[-2.5, 0, 4], legs=[], foot_offsets_mm=[], speed_pct=speed),
        ])
    steps.extend([stand_pose(speed_pct=65), face('stand')])
    return steps


def prog_macarena_dance(cycles: int = 2, speed: int = 75):
    seq = [face('macarena'), *sit_brace_enter(speed - 10)]
    for _ in range(cycles):
        seq.extend([
            # Right arm out straight, then left arm out straight
            op('pose', joints=leg_joints('front_right'), angles_deg=[-12.0, 42.0, 26.0], reference='absolute', speed_pct=speed),
            op('pose', joints=leg_joints('front_left'), angles_deg=[-12.0, 42.0, 26.0], reference='absolute', speed_pct=speed),
            # Flip / widen palms outward
            op('pose', joints=['front_left_shoulder', 'front_right_shoulder'], angles_deg=[-42.0, -42.0], reference='absolute', speed_pct=speed),
            # Cross right to left shoulder, left to right shoulder
            op('pose', joints=front_joints(), angles_deg=[-38.0, 36.0, 18.0, 18.0, 10.0, -28.0], reference='absolute', speed_pct=speed),
            op('pose', joints=front_joints(), angles_deg=[18.0, 10.0, -28.0, 18.0, 10.0, -28.0], reference='absolute', speed_pct=speed),
            # Hands up to head sides
            op('pose', joints=front_joints(), angles_deg=[-65.0, 22.0, 18.0, -65.0, 22.0, 18.0], reference='absolute', speed_pct=speed),
            # Upper-body shimmy in seated brace using unloaded front arms (keeping planted rear shoulders steady)
            op('pose', joints=front_joints(), angles_deg=[-74.0, 26.0, 20.0, -46.0, 26.0, 20.0], reference='absolute', speed_pct=min(100, speed + 10)),
            op('pose', joints=front_joints(), angles_deg=[-46.0, 26.0, 20.0, -74.0, 26.0, 20.0], reference='absolute', speed_pct=min(100, speed + 10)),
            op('pose', joints=front_joints(), angles_deg=[-60.0, 22.0, 18.0, -60.0, 22.0, 18.0], reference='absolute', speed_pct=speed),
        ])
    seq.extend([*sit_brace_exit(max(35, speed - 10)), face('stand')])
    return seq


def prog_disco_dance(cycles: int = 3, speed: int = 80):
    seq = [face('dance'), *sit_brace_enter(max(35, speed - 10))]
    # Left paw braces hip/waist while right paw points sky-high diagonal then across hip!
    seq.append(op('pose', joints=leg_joints('front_left'), angles_deg=[-32.0, 12.0, -36.0], reference='absolute', speed_pct=speed))
    for _ in range(cycles):
        seq.extend([
            op('pose', joints=front_joints(),
               angles_deg=[-42.0, 16.0, -30.0, -64.0, 50.0, 28.0], reference='absolute', speed_pct=speed),
            hold(0.25),
            op('pose', joints=front_joints(),
               angles_deg=[-26.0, 10.0, -38.0, 20.0, 6.0, -34.0], reference='absolute', speed_pct=speed),
            hold(0.25),
        ])
    seq.extend([*sit_brace_exit(max(35, speed - 10)), face('stand')])
    return seq


def prog_robot_poplock(speed: int = 95):
    # Crisp zero-taper discrete mechanical ticks + micro-holds
    return [
        face('freaky'),
        *sit_brace_enter(70),
        op('pose', joints=front_joints(), angles_deg=[-45.0, 30.0, 0.0, 0.0, 14.0, -64.0], reference='absolute', speed_pct=speed, taper_deg=0),
        hold(0.22),
        op('pose', joints=front_joints(), angles_deg=[-45.0, 30.0, 0.0, -45.0, 30.0, 0.0], reference='absolute', speed_pct=speed, taper_deg=0),
        hold(0.22),
        op('pose', joints=front_joints(), angles_deg=[-15.0, 48.0, 24.0, -70.0, 10.0, -20.0], reference='absolute', speed_pct=speed, taper_deg=0),
        hold(0.22),
        op('pose', joints=front_joints(), angles_deg=[-70.0, 10.0, -20.0, -15.0, 48.0, 24.0], reference='absolute', speed_pct=speed, taper_deg=0),
        hold(0.22),
        op('pose', joints=front_joints(), angles_deg=[12.0, 28.0, 10.0, 12.0, 28.0, 10.0], reference='absolute', speed_pct=speed, taper_deg=0),
        hold(0.25),
        *sit_brace_exit(70),
        face('stand'),
    ]


def prog_headbang_rock(cycles: int = 4, speed: int = 95):
    return [
        face('excited'),
        op('body', translation_mm=[-3, 0, -2], rotation_deg=[0, 2, 0], legs=[], foot_offsets_mm=[], speed_pct=70),
        *[a for _ in range(cycles) for a in (
            op('body', translation_mm=[2, 0, -1], rotation_deg=[0, 6, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
            op('body', translation_mm=[-2, 0, 1], rotation_deg=[0, -6, 0], legs=[], foot_offsets_mm=[], speed_pct=speed),
        )],
        op('body', translation_mm=[3, 0, 2], rotation_deg=[0, -2, 0], legs=[], foot_offsets_mm=[], speed_pct=65),
        face('stand'),
    ]


def prog_cornering_ride(kind: str = 'motorcycle', cycles: int = 3, speed: int = 75):
    """Closed-chain banking, carving, and cornering (motorcycle passes, surfing, slalom skiing)."""
    if kind == 'slalom':
        return [
            face('excited'),
            op('body', translation_mm=[1, 0, 1], rotation_deg=[0, 1, 0], legs=[], foot_offsets_mm=[], speed_pct=65),
            *[a for _ in range(cycles) for a in (
                op('body', translation_mm=[0, 4, 0], rotation_deg=[-2.5, 0, 4], legs=[], foot_offsets_mm=[], speed_pct=speed),
                op('body', translation_mm=[0, -8, 0], rotation_deg=[5, 0, -8], legs=[], foot_offsets_mm=[], speed_pct=speed),
                op('body', translation_mm=[0, 4, 0], rotation_deg=[-2.5, 0, 4], legs=[], foot_offsets_mm=[], speed_pct=speed),
            )],
            op('body', translation_mm=[-1, 0, -1], rotation_deg=[0, -1, 0], legs=[], foot_offsets_mm=[], speed_pct=60),
            face('stand'),
        ]
    # Motorcycle / racecar mountain-pass banking: forward lean, smooth banking left/right + throttle pitch
    return [
        face('excited'),
        op('body', translation_mm=[2, 0, 1], rotation_deg=[0, 1, 0], legs=[], foot_offsets_mm=[], speed_pct=65, taper_deg=2),
        *[a for _ in range(cycles) for a in (
            op('body', translation_mm=[-1, 4, 0], rotation_deg=[-2.5, 0.5, 4], legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=2),
            hold(0.25),
            op('body', translation_mm=[1, -4, 0], rotation_deg=[2.5, -0.5, -4], legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=2),
            op('body', translation_mm=[-1, -4, 0], rotation_deg=[2.5, 0.5, -4], legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=2),
            hold(0.25),
            op('body', translation_mm=[1, 4, 0], rotation_deg=[-2.5, -0.5, 4], legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=2),
        )],
        op('body', translation_mm=[-2, 0, -1], rotation_deg=[0, -1, 0], legs=[], foot_offsets_mm=[], speed_pct=60, taper_deg=2),
        face('stand'),
    ]


# ---------------------------------------------------------------------------
# Pillar 4: Theatrical Acting, Absurd Mimes, and Impressions (22 families)
# ---------------------------------------------------------------------------

def prog_hamlet_scene(speed: int = 55):
    """Hamlet ('Alas, poor Yorick' / 'To be or not to be'): seated contemplation,
    right hand raised holding imaginary skull, gaze pitched toward hand, solemn
    pause, sorrowful shake, rise, and theatrical bow."""
    return [
        face('thinking'),
        *sit_brace_enter(speed),
        # Raise right hand forward-up holding Yorick's skull; left hand tucked to chest
        op('pose', joints=front_joints(),
           angles_deg=[16.0, 8.0, -34.0, -24.0, 48.0, 24.0],
           reference='absolute', speed_pct=speed, taper_deg=3),
        hold(1.0),
        face('sad'),
        # Contemplative tilt & slight raise of the skull (unloaded front limbs only)
        op('pose', joints=front_joints(),
           angles_deg=[20.0, 12.0, -30.0, -32.0, 54.0, 28.0],
           reference='absolute', speed_pct=max(30, speed - 10), taper_deg=3),
        hold(1.1),
        # Gentle solemn shake of the raised hand
        op('pose', joints=leg_joints('front_right'),
           angles_deg=[-18.0, 50.0, 24.0], reference='absolute', speed_pct=max(30, speed - 10)),
        op('pose', joints=leg_joints('front_right'),
           angles_deg=[-36.0, 50.0, 24.0], reference='absolute', speed_pct=max(30, speed - 10)),
        op('pose', joints=leg_joints('front_right'),
           angles_deg=[-26.0, 48.0, 22.0], reference='absolute', speed_pct=max(30, speed - 10)),
        # Lower hand and return to standing for curtain-call bow
        *sit_brace_exit(speed),
        face('bow'),
        op('body', translation_mm=[-6, 0, -3], rotation_deg=[0, 8, 0], legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=3),
        hold(0.9),
        op('body', translation_mm=[6, 0, 3], rotation_deg=[0, -8, 0], legs=[], foot_offsets_mm=[], speed_pct=speed, taper_deg=3),
        face('stand'),
    ]


def prog_knead_bread(cycles: int = 3, speed: int = 70):
    """Kneading a loaf of bread: seated baker brace so both front paws are free,
    rhythmic alternating right and left front-paw lift -> forward press-down ->
    fold-back cycles, then clean return to standing."""
    steps = [
        face('happy'),
        *sit_brace_enter(speed - 5),
    ]
    for _ in range(cycles):
        steps.extend([
            # Right paw lifts over dough while left paw folds back; then press right paw forward-down
            op('pose', joints=front_joints(),
               angles_deg=[14.0, 14.0, -34.0, -16.0, 42.0, 18.0],
               reference='absolute', speed_pct=speed + 5),
            op('pose', joints=leg_joints('front_right'),
               angles_deg=[-6.0, 22.0, -16.0],
               reference='absolute', speed_pct=speed, taper_deg=3),
            # Left paw lifts over dough while right paw folds back; then press left paw forward-down
            op('pose', joints=front_joints(),
               angles_deg=[-16.0, 42.0, 18.0, 14.0, 14.0, -34.0],
               reference='absolute', speed_pct=speed + 5),
            op('pose', joints=leg_joints('front_left'),
               angles_deg=[-6.0, 22.0, -16.0],
               reference='absolute', speed_pct=speed, taper_deg=3),
        ])
    steps.extend([
        *sit_brace_exit(speed - 5),
        face('stand'),
    ])
    return steps


def prog_sprinkler_dance(side: str = 'right', cycles: int = 2, speed: int = 80):
    """The sprinkler dance: seated brace, one paw tucked behind head/chest while
    the active arm extends and pulses across 4 discrete lateral sprinkler ticks
    then sweeps smoothly back."""
    active = f'front_{side}'
    tucked = 'front_left' if side == 'right' else 'front_right'
    seq = [
        face('dance'),
        *sit_brace_enter(speed - 10),
        op('pose', joints=[*leg_joints(tucked), *leg_joints(active)],
           angles_deg=[-58.0, 18.0, -18.0, -12.0, 44.0, 22.0],
           reference='absolute', speed_pct=speed),
    ]
    for _ in range(cycles):
        for sh in (-28.0, -44.0, -60.0, -76.0):
            seq.extend([
                op('pose', joints=[f'{active}_shoulder', f'{active}_crank'],
                   angles_deg=[sh, 28.0], reference='absolute', speed_pct=min(100, speed + 10)),
                op('pose', joints=[f'{active}_crank'],
                   angles_deg=[16.0], reference='absolute', speed_pct=min(100, speed + 10)),
            ])
        # Smooth sweep reset back to start of arc
        seq.append(op('pose', joints=[f'{active}_shoulder', f'{active}_crank'],
                      angles_deg=[-12.0, 22.0], reference='absolute', speed_pct=speed, taper_deg=3))
    seq.extend([*sit_brace_exit(speed - 10), face('stand')])
    return seq


def prog_frog_impression(hops: int = 2, speed: int = 85):
    """Frog impression: deep wide frog crouch, ribbit chest/throat pulse,
    energetic upward/forward spring hop and squat landing, curious fly scan,
    and return to stand."""
    frog_squat = [-18.0, -16.0, 24.0, -18.0, -16.0, 24.0, -14.0, -14.0, 18.0, -14.0, -14.0, 18.0]
    frog_leap = [-8.0, 28.0, -42.0, -8.0, 28.0, -42.0, -8.0, 22.0, -34.0, -8.0, 22.0, -34.0]
    seq = [
        face('excited'),
        op('pose', joints=list(JOINTS), angles_deg=frog_squat, reference='absolute', speed_pct=65, taper_deg=2),
        # Throat/body ribbit pulse in squat
        op('pose', joints=['front_left_carrier', 'front_right_carrier'], angles_deg=[-4.0, -4.0], reference='absolute', speed_pct=80),
        op('pose', joints=['front_left_carrier', 'front_right_carrier'], angles_deg=[-14.0, -14.0], reference='absolute', speed_pct=80),
        hold(0.35),
    ]
    for _ in range(hops):
        seq.extend([
            # Explosive frog hop extension + soft squat landing
            op('pose', joints=list(JOINTS), angles_deg=frog_leap, reference='absolute', speed_pct=min(100, speed + 15)),
            op('pose', joints=list(JOINTS), angles_deg=frog_squat, reference='absolute', speed_pct=speed, taper_deg=4),
            hold(0.35),
        ])
    seq.extend([
        face('happy'),
        stand_pose(speed_pct=65),
        face('stand'),
    ])
    return seq


def prog_drum_set(cycles: int = 3, speed: int = 90):
    """Imaginary drum set: seated rear brace, fast alternating snare/tom strikes
    across left/center/right + high double-paw cymbal crash!"""
    seq = [
        face('excited'),
        *sit_brace_enter(70),
        op('pose', joints=front_joints(),
           angles_deg=[-22.0, 32.0, 14.0, -22.0, 32.0, 14.0], reference='absolute', speed_pct=80),
    ]
    for _ in range(cycles):
        seq.extend([
            # Right stick snare hit
            op('pose', joints=leg_joints('front_right'), angles_deg=[-12.0, 44.0, -4.0], reference='absolute', speed_pct=speed),
            op('pose', joints=leg_joints('front_right'), angles_deg=[-22.0, 28.0, 18.0], reference='absolute', speed_pct=speed),
            # Left stick snare hit
            op('pose', joints=leg_joints('front_left'), angles_deg=[-12.0, 44.0, -4.0], reference='absolute', speed_pct=speed),
            op('pose', joints=leg_joints('front_left'), angles_deg=[-22.0, 28.0, 18.0], reference='absolute', speed_pct=speed),
            # Outer floor-tom fill
            op('pose', joints=leg_joints('front_right'), angles_deg=[-48.0, 42.0, -2.0], reference='absolute', speed_pct=speed),
            op('pose', joints=leg_joints('front_right'), angles_deg=[-22.0, 28.0, 18.0], reference='absolute', speed_pct=speed),
        ])
    # Big double-hand overhead cymbal crash!
    seq.extend([
        face('celebrate'),
        op('pose', joints=front_joints(),
           angles_deg=[-54.0, 52.0, 28.0, -54.0, 52.0, 28.0], reference='absolute', speed_pct=100),
        hold(0.55),
        *sit_brace_exit(70),
        face('stand'),
    ])
    return seq


def prog_air_guitar(cycles: int = 4, speed: int = 90):
    seq = [
        face('excited'),
        *sit_brace_enter(70),
        # Left paw frets high guitar neck; right paw poised above strings
        op('pose', joints=front_joints(),
           angles_deg=[-56.0, 42.0, 20.0, -10.0, 26.0, 12.0], reference='absolute', speed_pct=80),
    ]
    for _ in range(cycles):
        seq.extend([
            op('pose', joints=['front_right_shoulder', 'front_right_carrier', 'front_right_crank'],
               angles_deg=[14.0, 42.0, -10.0], reference='absolute', speed_pct=speed),
            op('pose', joints=['front_right_shoulder', 'front_right_carrier', 'front_right_crank'],
               angles_deg=[-26.0, 22.0, 18.0], reference='absolute', speed_pct=speed),
        ])
    seq.extend([hold(0.35), *sit_brace_exit(70), face('stand')])
    return seq


def prog_play_piano(cycles: int = 2, speed: int = 75):
    seq = [
        face('love'),
        *sit_brace_enter(65),
        op('pose', joints=front_joints(),
           angles_deg=[-18.0, 34.0, 14.0, -18.0, 34.0, 14.0], reference='absolute', speed_pct=speed),
    ]
    for _ in range(cycles):
        for sh_l, sh_r in [(-46.0, 10.0), (-20.0, -20.0), (10.0, -46.0), (-20.0, -20.0)]:
            seq.extend([
                op('pose', joints=front_joints(),
                   angles_deg=[sh_l, 40.0, 4.0, sh_r, 28.0, 18.0], reference='absolute', speed_pct=speed),
                op('pose', joints=front_joints(),
                   angles_deg=[sh_l, 28.0, 18.0, sh_r, 40.0, 4.0], reference='absolute', speed_pct=speed),
            ])
    seq.extend([*sit_brace_exit(65), face('stand')])
    return seq


def prog_conduct_orchestra(cycles: int = 3, speed: int = 75):
    seq = [
        face('excited'),
        *sit_brace_enter(65),
        op('pose', joints=front_joints(),
           angles_deg=[-28.0, 36.0, 18.0, -28.0, 36.0, 18.0], reference='absolute', speed_pct=speed),
    ]
    for _ in range(cycles):
        seq.extend([
            # Downbeat
            op('pose', joints=front_joints(), angles_deg=[-16.0, 44.0, -4.0, -16.0, 44.0, -4.0], reference='absolute', speed_pct=speed),
            # Outward beat 2
            op('pose', joints=front_joints(), angles_deg=[-54.0, 36.0, 14.0, -54.0, 36.0, 14.0], reference='absolute', speed_pct=speed),
            # Upbeat 3
            op('pose', joints=front_joints(), angles_deg=[-32.0, 48.0, 28.0, -32.0, 48.0, 28.0], reference='absolute', speed_pct=speed),
        ])
    seq.extend([hold(0.5), *sit_brace_exit(65), face('stand')])
    return seq


def prog_stir_pot(side: str = 'right', cycles: int = 2, taste: bool = True, speed: int = 70):
    leg = f'front_{side}'
    sign = 1 if side == 'left' else -1
    shift_in, shift_out = weight_shift_for(leg, speed)
    pts = [[20, sign * 12, 26]]
    for i in range(1, 8 * cycles + 1):
        theta = 2 * math.pi * i / 8
        pts.append([round(20 + 10 * math.cos(theta), 2), round(sign * (12 + 10 * math.sin(theta)), 2), 26])
    seq = [
        face('thinking'),
        shift_in,
        *foot_Waypoints(leg, pts, speed_pct=speed),
    ]
    if taste:
        seq.extend([
            op('pose', joints=leg_joints(leg), angles_deg=[-18.0, 48.0, 26.0], reference='absolute', speed_pct=max(35, speed - 10)),
            hold(0.6),
            face('love'),
            stand_pose(speed_pct=speed),
            face('stand'),
        ])
        return seq
    seq.append(op('feet', legs=[leg], offsets_mm=[[-pts[-1][0], -pts[-1][1], -pts[-1][2]]], speed_pct=speed))
    seq.extend([shift_out, face('stand')])
    return seq


def prog_drink_cup(side: str = 'right', speed: int = 60):
    leg = f'front_{side}'
    sign = 1 if side == 'left' else -1
    shift_in, _ = weight_shift_for(leg, speed)
    return [
        face('happy'),
        shift_in,
        op('feet', legs=[leg], offsets_mm=[[22, sign * 14, 42]], speed_pct=speed),
        op('pose', joints=leg_joints(leg), angles_deg=[-18.0, 50.0, 28.0], reference='absolute', speed_pct=max(35, speed - 10)),
        op('body', translation_mm=[0, 0, 0], rotation_deg=[0, -5, 0], legs=[], foot_offsets_mm=[], speed_pct=45),
        hold(0.85),
        op('body', translation_mm=[0, 0, 0], rotation_deg=[0, 5, 0], legs=[], foot_offsets_mm=[], speed_pct=45),
        stand_pose(speed_pct=speed),
        face('stand'),
    ]


def prog_wash_windows(hands_mode: str = 'one', side: str = 'right', cycles: int = 3, speed: int = 75):
    if hands_mode == 'both':
        seq = [face('happy'), *sit_brace_enter(65),
               op('pose', joints=front_joints(), angles_deg=[-20.0, 42.0, 20.0, -20.0, 42.0, 20.0], reference='absolute', speed_pct=speed)]
        for _ in range(cycles):
            seq.extend([
                op('pose', joints=['front_left_shoulder', 'front_right_shoulder'], angles_deg=[-54.0, 12.0], reference='absolute', speed_pct=speed),
                op('pose', joints=['front_left_shoulder', 'front_right_shoulder'], angles_deg=[12.0, -54.0], reference='absolute', speed_pct=speed),
            ])
        seq.extend([*sit_brace_exit(65), face('stand')])
        return seq
    leg = f'front_{side}'
    sign = 1 if side == 'left' else -1
    shift_in, shift_out = weight_shift_for(leg, speed - 10)
    return [
        face('happy'),
        shift_in,
        op('feet', legs=[leg], offsets_mm=[[20, sign * 14, 48]], speed_pct=speed),
        *[a for _ in range(cycles) for a in (
            op('feet', legs=[leg], offsets_mm=[[0, sign * 12, 6]], speed_pct=speed),
            op('feet', legs=[leg], offsets_mm=[[0, -sign * 18, -6]], speed_pct=speed),
            op('feet', legs=[leg], offsets_mm=[[0, sign * 6, 0]], speed_pct=speed),
        )],
        op('feet', legs=[leg], offsets_mm=[[-20, -sign * 14, -48]], speed_pct=speed),
        shift_out,
        face('stand'),
    ]


def prog_hammer_nail(side: str = 'right', cycles: int = 4, speed: int = 85):
    active = f'front_{side}'
    helper = 'front_left' if side == 'right' else 'front_right'
    seq = [
        face('angry'),
        *sit_brace_enter(65),
        # Helper paw holds imaginary nail low; active paw cocks hammer high
        op('pose', joints=[*leg_joints(helper), *leg_joints(active)],
           angles_deg=[10.0, 26.0, 4.0, -20.0, 48.0, 28.0], reference='absolute', speed_pct=75),
    ]
    for _ in range(cycles):
        seq.extend([
            op('pose', joints=leg_joints(active), angles_deg=[-16.0, 38.0, -8.0], reference='absolute', speed_pct=min(100, speed + 10)),
            op('pose', joints=leg_joints(active), angles_deg=[-20.0, 48.0, 28.0], reference='absolute', speed_pct=speed - 15),
        ])
    seq.extend([*sit_brace_exit(65), face('stand')])
    return seq


def prog_lift_barbell():
    """Weightlifter straining to clean-and-jerk a heavy barbell."""
    return [
        face('angry'),
        *sit_brace_enter(60),
        # Reach low to grip the heavy barbell
        op('pose', joints=front_joints(),
           angles_deg=[-24.0, 20.0, -28.0, -24.0, 20.0, -28.0], reference='absolute', speed_pct=55),
        hold(0.5),
        # Slow straining clean to chest with slight left/right quiver
        op('pose', joints=front_joints(),
           angles_deg=[-32.0, 34.0, 2.0, -32.0, 34.0, 2.0], reference='absolute', speed_pct=28),
        op('pose', joints=['front_left_crank', 'front_right_crank'],
           angles_deg=[10.0, 6.0], reference='absolute', speed_pct=25),
        op('pose', joints=['front_left_crank', 'front_right_crank'],
           angles_deg=[8.0, 12.0], reference='absolute', speed_pct=25),
        # Overhead lockout!
        face('celebrate'),
        op('pose', joints=front_joints(),
           angles_deg=[-48.0, 54.0, 28.0, -48.0, 54.0, 28.0], reference='absolute', speed_pct=45, taper_deg=3),
        hold(1.1),
        *sit_brace_exit(60),
        face('stand'),
    ]


def prog_shadow_boxing(cycles: int = 2, speed: int = 90):
    seq = [
        face('angry'),
        *sit_brace_enter(70),
        # Guard up
        op('pose', joints=front_joints(),
           angles_deg=[-22.0, 24.0, 8.0, -22.0, 24.0, 8.0], reference='absolute', speed_pct=80),
    ]
    for _ in range(cycles):
        seq.extend([
            # Left jab
            op('pose', joints=leg_joints('front_left'), angles_deg=[-10.0, 46.0, 26.0], reference='absolute', speed_pct=speed),
            op('pose', joints=leg_joints('front_left'), angles_deg=[-22.0, 24.0, 8.0], reference='absolute', speed_pct=speed),
            # Right cross
            op('pose', joints=leg_joints('front_right'), angles_deg=[-8.0, 48.0, 28.0], reference='absolute', speed_pct=min(100, speed + 5)),
            op('pose', joints=leg_joints('front_right'), angles_deg=[-22.0, 24.0, 8.0], reference='absolute', speed_pct=speed),
            # Bob & weave guard slip using unloaded front arms (keeping planted rear shoulders steady)
            op('pose', joints=front_joints(), angles_deg=[-36.0, 18.0, -4.0, -12.0, 30.0, 14.0], reference='absolute', speed_pct=85),
            op('pose', joints=front_joints(), angles_deg=[-12.0, 30.0, 14.0, -36.0, 18.0, -4.0], reference='absolute', speed_pct=85),
            op('pose', joints=front_joints(), angles_deg=[-22.0, 24.0, 8.0, -22.0, 24.0, 8.0], reference='absolute', speed_pct=80),
        ])
    seq.extend([*sit_brace_exit(70), face('stand')])
    return seq


def prog_dj_turntable(cycles: int = 4, speed: int = 90):
    seq = [
        face('excited'),
        *sit_brace_enter(70),
        # Left paw holds headphone at ear; right paw over turntable platter
        op('pose', joints=front_joints(),
           angles_deg=[-68.0, 24.0, 18.0, -24.0, 36.0, 10.0], reference='absolute', speed_pct=80),
        # Record scratch oscillation on crank!
        op('oscillate', joint='front_right_crank', amplitude_deg=16, cycles=cycles, speed_pct=speed),
        # Raise right hand for the bass drop!
        face('celebrate'),
        op('pose', joints=leg_joints('front_right'), angles_deg=[-56.0, 52.0, 28.0], reference='absolute', speed_pct=95),
        hold(0.4),
        op('pose', joints=leg_joints('front_right'), angles_deg=[-24.0, 36.0, 6.0], reference='absolute', speed_pct=95),
        *sit_brace_exit(70),
        face('stand'),
    ]
    return seq


def prog_row_boat(cycles: int = 3, speed: int = 70):
    seq = [face('happy'), *sit_brace_enter(65)]
    for _ in range(cycles):
        seq.extend([
            # Reach oars forward
            op('pose', joints=front_joints(),
               angles_deg=[-20.0, 46.0, 26.0, -20.0, 46.0, 26.0], reference='absolute', speed_pct=speed),
            # Pull oars back powerfully toward ribs
            op('pose', joints=front_joints(),
               angles_deg=[-44.0, 14.0, -34.0, -44.0, 14.0, -34.0], reference='absolute', speed_pct=speed - 5, taper_deg=2),
        ])
    seq.extend([*sit_brace_exit(65), face('stand')])
    return seq


def prog_cast_fishing(speed: int = 80):
    return [
        face('thinking'),
        *sit_brace_enter(65),
        # Wind rod back overhead with both hands
        op('pose', joints=front_joints(),
           angles_deg=[-36.0, 24.0, 24.0, -36.0, 24.0, 24.0], reference='absolute', speed_pct=65),
        hold(0.35),
        # Crisp forward cast!
        op('pose', joints=front_joints(),
           angles_deg=[-14.0, 48.0, 26.0, -14.0, 48.0, 26.0], reference='absolute', speed_pct=min(100, speed + 15)),
        hold(0.9),
        # Bite on the line! Reel in with right hand while left holds rod!
        face('surprised'),
        op('pose', joints=leg_joints('front_left'), angles_deg=[-18.0, 44.0, 24.0], reference='absolute', speed_pct=85),
        op('oscillate', joint='front_right_crank', amplitude_deg=16, cycles=4, speed_pct=90),
        face('celebrate'),
        hold(0.5),
        *sit_brace_exit(65),
        face('stand'),
    ]


def prog_dig_hole(cycles: int = 4, speed: int = 85):
    steps = [
        face('excited'),
        op('body', translation_mm=[-4, 0, -5], rotation_deg=[0, 4, 0], legs=[], foot_offsets_mm=[], speed_pct=70),
    ]
    for _ in range(cycles):
        for leg in ('front_right', 'front_left'):
            steps.extend([
                op('feet', legs=[leg], offsets_mm=[[18, 0, 18]], speed_pct=speed),
                op('feet', legs=[leg], offsets_mm=[[-18, 0, -18]], speed_pct=min(100, speed + 10)),
            ])
    steps.extend([
        op('body', translation_mm=[4, 0, 5], rotation_deg=[0, -4, 0], legs=[], foot_offsets_mm=[], speed_pct=65),
        face('stand'),
    ])
    return steps


def prog_bird_airplane(kind: str = 'bird', cycles: int = 3, speed: int = 75):
    if kind == 'airplane':
        return [
            face('happy'),
            *sit_brace_enter(65),
            op('pose', joints=front_joints(),
               angles_deg=[-72.0, 34.0, 12.0, -72.0, 34.0, 12.0], reference='absolute', speed_pct=speed),
            hold(0.5),
            # Bank left, then bank right
            op('pose', joints=['front_left_shoulder', 'front_right_shoulder'],
               angles_deg=[-50.0, -84.0], reference='absolute', speed_pct=speed - 10, taper_deg=3),
            hold(0.6),
            op('pose', joints=['front_left_shoulder', 'front_right_shoulder'],
               angles_deg=[-84.0, -50.0], reference='absolute', speed_pct=speed - 10, taper_deg=3),
            hold(0.6),
            op('pose', joints=['front_left_shoulder', 'front_right_shoulder'],
               angles_deg=[-72.0, -72.0], reference='absolute', speed_pct=speed - 10),
            *sit_brace_exit(65),
            face('stand'),
        ]
    # Bird flapping wings
    seq = [face('excited'), *sit_brace_enter(65)]
    for _ in range(cycles):
        seq.extend([
            op('pose', joints=front_joints(),
               angles_deg=[-78.0, 42.0, 20.0, -78.0, 42.0, 20.0], reference='absolute', speed_pct=speed),
            op('pose', joints=front_joints(),
               angles_deg=[-32.0, 24.0, -8.0, -32.0, 24.0, -8.0], reference='absolute', speed_pct=speed),
        ])
    seq.extend([*sit_brace_exit(65), face('stand')])
    return seq


def prog_cat_dog_antics(kind: str = 'play_bow', cycles: int = 3, speed: int = 80):
    if kind == 'cat_pounce':
        return [
            face('curious'),
            # Low stalk crouch + pre-pounce butt wiggle!
            op('body', translation_mm=[-6, 0, -6], rotation_deg=[0, 3, 0], legs=[], foot_offsets_mm=[], speed_pct=60),
            *[a for _ in range(cycles) for a in (
                op('body', translation_mm=[0, 7, 0], rotation_deg=[0, 0, -5], legs=[], foot_offsets_mm=[], speed_pct=85),
                op('body', translation_mm=[0, -14, 0], rotation_deg=[0, 0, 10], legs=[], foot_offsets_mm=[], speed_pct=85),
                op('body', translation_mm=[0, 7, 0], rotation_deg=[0, 0, -5], legs=[], foot_offsets_mm=[], speed_pct=85),
            )],
            hold(0.35),
            face('excited'),
            # Pounce forward and settle back to stand!
            op('body', translation_mm=[14, 0, 10], rotation_deg=[0, -4, 0], legs=[], foot_offsets_mm=[], speed_pct=100),
            op('body', translation_mm=[-8, 0, -4], rotation_deg=[0, 1, 0], legs=[], foot_offsets_mm=[], speed_pct=75, taper_deg=3),
            face('stand'),
        ]
    # Dog play-bow + happy closed-chain tail wag (no planted shoulder scrubbing)!
    wag_spd = min(100, speed + 10)
    return [
        face('happy'),
        op('body', translation_mm=[-4, 0, -2], rotation_deg=[0, 5, 0], legs=[], foot_offsets_mm=[], speed_pct=70, taper_deg=2),
        *[a for _ in range(cycles) for a in (
            op('body', translation_mm=[0, 5, 0], rotation_deg=[-2, 0, -4], legs=[], foot_offsets_mm=[], speed_pct=wag_spd),
            op('body', translation_mm=[0, -10, 0], rotation_deg=[4, 0, 8], legs=[], foot_offsets_mm=[], speed_pct=wag_spd),
            op('body', translation_mm=[0, 5, 0], rotation_deg=[-2, 0, -4], legs=[], foot_offsets_mm=[], speed_pct=wag_spd),
        )],
        op('body', translation_mm=[4, 0, 2], rotation_deg=[0, -5, 0], legs=[], foot_offsets_mm=[], speed_pct=70, taper_deg=2),
        face('stand'),
    ]


def prog_crab_turtle(kind: str = 'crab', speed: int = 75):
    if kind == 'turtle':
        peek_pose = [0.0, -4.0, -62.08] * 4
        return [
            face('surprised'),
            # Retract quickly into shell!
            op('pose', joints=list(JOINTS), angles_deg=list(REST_ANGLES), reference='absolute', speed_pct=85, taper_deg=3),
            hold(1.0),
            # Cautiously peek out!
            face('curious'),
            op('pose', joints=list(JOINTS), angles_deg=peek_pose, reference='absolute', speed_pct=30, taper_deg=3),
            op('body', translation_mm=[5, 0, 4], rotation_deg=[0, -2, 6], legs=[], foot_offsets_mm=[], speed_pct=30),
            hold(0.6),
            op('body', translation_mm=[0, 0, 0], rotation_deg=[0, 0, -12], legs=[], foot_offsets_mm=[], speed_pct=30),
            hold(0.6),
            stand_pose(speed_pct=55),
            face('stand'),
        ]
    # Crab scuttle + raised claw snaps!
    return [
        face('crab'),
        op('gait', command='crab', speed_pct=speed, cycles=3),
        op('gait', command='crab_right', speed_pct=speed, cycles=3),
        *sit_brace_enter(70),
        op('pose', joints=front_joints(), angles_deg=[-62.0, 42.0, 22.0, -62.0, 42.0, 22.0], reference='absolute', speed_pct=85),
        op('oscillate', joint='front_left_crank', amplitude_deg=14, cycles=2, speed_pct=90),
        op('oscillate', joint='front_right_crank', amplitude_deg=14, cycles=2, speed_pct=90),
        *sit_brace_exit(70),
        face('stand'),
    ]


def prog_dramatic_theater(scene: str = 'romeo'):
    if scene == 'superhero':
        # Superhero landing: tall leap posture -> dramatic 3-point crouched landing with right fist forward -> slow heroic rise!
        hero_crouch = [-14.0, -18.0, 22.0, -14.0, -18.0, 22.0, -24.0, -16.0, 14.0, 8.0, 22.0, 28.0]
        return [
            face('angry'),
            op('body', translation_mm=[0, 0, 7], rotation_deg=[0, -1.5, 0], legs=[], foot_offsets_mm=[], speed_pct=85),
            op('pose', joints=list(JOINTS), angles_deg=hero_crouch, reference='absolute', speed_pct=95, taper_deg=3),
            hold(1.0),
            face('stand'),
            stand_pose(speed_pct=40, taper_deg=4),
        ]
    if scene == 'faint':
        return [
            face('surprised'),
            *sit_brace_enter(70),
            # Back of paw to forehead dramatically!
            op('pose', joints=leg_joints('front_right'), angles_deg=[-66.0, 26.0, 20.0], reference='absolute', speed_pct=75),
            hold(0.6),
            face('dead'),
            *sit_brace_exit(65),
            op('pose', joints=list(JOINTS), angles_deg=list(REST_ANGLES), reference='absolute', speed_pct=45, taper_deg=4),
            hold(1.2),
            face('surprised'),
            stand_pose(speed_pct=75),
            face('stand'),
        ]
    if scene == 'detective':
        return [
            face('thinking'),
            op('body', translation_mm=[4, 0, 3], rotation_deg=[0, 5, 6], legs=[], foot_offsets_mm=[], speed_pct=45),
            hold(0.7),
            op('body', translation_mm=[0, -8, 0], rotation_deg=[0, 0, -12], legs=[], foot_offsets_mm=[], speed_pct=45),
            hold(0.7),
            face('excited'),
            op('body', translation_mm=[-4, 8, -3], rotation_deg=[0, -5, 6], legs=[], foot_offsets_mm=[], speed_pct=75),
            face('stand'),
        ]
    # Romeo reaching up to Juliet's balcony
    return [
        face('love'),
        *sit_brace_enter(60),
        op('pose', joints=front_joints(),
           angles_deg=[14.0, 10.0, -32.0, -28.0, 56.0, 30.0], reference='absolute', speed_pct=55, taper_deg=3),
        hold(1.1),
        # Hand to heart, then reach out again
        op('pose', joints=leg_joints('front_right'), angles_deg=[18.0, 12.0, -28.0], reference='absolute', speed_pct=55),
        hold(0.5),
        op('pose', joints=leg_joints('front_right'), angles_deg=[-28.0, 56.0, 30.0], reference='absolute', speed_pct=55, taper_deg=3),
        hold(0.8),
        *sit_brace_exit(60),
        face('stand'),
    ]


def prog_juggle(cycles: int = 3, speed: int = 85):
    seq = [
        face('excited'),
        *sit_brace_enter(70),
        op('pose', joints=front_joints(),
           angles_deg=[-24.0, 30.0, 10.0, -24.0, 44.0, 24.0], reference='absolute', speed_pct=speed),
    ]
    for _ in range(cycles):
        seq.extend([
            op('pose', joints=front_joints(),
               angles_deg=[-36.0, 48.0, 26.0, -16.0, 26.0, 4.0], reference='absolute', speed_pct=speed),
            op('pose', joints=front_joints(),
               angles_deg=[-16.0, 26.0, 4.0, -36.0, 48.0, 26.0], reference='absolute', speed_pct=speed),
        ])
    seq.extend([*sit_brace_exit(70), face('stand')])
    return seq


def prog_wizard_spell(speed: int = 70):
    return [
        face('thinking'),
        *sit_brace_enter(65),
        op('pose', joints=front_joints(),
           angles_deg=[-48.0, 24.0, -10.0, -48.0, 24.0, -10.0], reference='absolute', speed_pct=45, taper_deg=3),
        op('pose', joints=front_joints(),
           angles_deg=[-34.0, 46.0, 22.0, -34.0, 46.0, 22.0], reference='absolute', speed_pct=50, taper_deg=3),
        op('oscillate', joint='front_right_shoulder', amplitude_deg=20, cycles=2, speed_pct=80),
        face('excited'),
        op('pose', joints=front_joints(),
           angles_deg=[-12.0, 52.0, 28.0, -12.0, 52.0, 28.0], reference='absolute', speed_pct=100),
        hold(0.7),
        *sit_brace_exit(65),
        face('stand'),
    ]


def prog_zombie_thriller(cycles: int = 2, speed: int = 75):
    seq = [
        face('freaky'),
        *sit_brace_enter(60),
        op('pose', joints=front_joints(),
           angles_deg=[-14.0, 44.0, 22.0, -14.0, 44.0, 22.0], reference='absolute', speed_pct=55),
    ]
    for _ in range(cycles):
        seq.extend([
            op('pose', joints=['front_left_shoulder', 'front_right_shoulder'],
               angles_deg=[-46.0, 12.0], reference='absolute', speed_pct=speed, taper_deg=0),
            hold(0.3),
            op('pose', joints=['front_left_shoulder', 'front_right_shoulder'],
               angles_deg=[12.0, -46.0], reference='absolute', speed_pct=speed, taper_deg=0),
            hold(0.3),
        ])
    seq.extend([*sit_brace_exit(60), face('stand')])
    return seq


def prog_trex(speed: int = 80):
    return [
        face('angry'),
        *sit_brace_enter(70),
        op('pose', joints=front_joints(),
           angles_deg=[14.0, 18.0, -44.0, 14.0, 18.0, -44.0], reference='absolute', speed_pct=speed),
        op('oscillate', joint='front_left_crank', amplitude_deg=10, cycles=2, speed_pct=90),
        op('oscillate', joint='front_right_crank', amplitude_deg=10, cycles=2, speed_pct=90),
        op('pose', joints=front_joints(), angles_deg=[22.0, 24.0, -38.0, 6.0, 12.0, -50.0], reference='absolute', speed_pct=85),
        op('pose', joints=front_joints(), angles_deg=[6.0, 12.0, -50.0, 22.0, 24.0, -38.0], reference='absolute', speed_pct=85),
        op('pose', joints=front_joints(), angles_deg=[14.0, 18.0, -44.0, 14.0, 18.0, -44.0], reference='absolute', speed_pct=75),
        *sit_brace_exit(70),
        face('stand'),
    ]


def prog_karate(speed: int = 90):
    return [
        face('bow'),
        op('body', translation_mm=[-5, 0, -2], rotation_deg=[0, 7, 0], legs=[], foot_offsets_mm=[], speed_pct=60, taper_deg=2),
        hold(0.5),
        op('body', translation_mm=[5, 0, 2], rotation_deg=[0, -7, 0], legs=[], foot_offsets_mm=[], speed_pct=65, taper_deg=2),
        face('angry'),
        *sit_brace_enter(75),
        op('pose', joints=front_joints(),
           angles_deg=[-72.0, 44.0, 22.0, -72.0, 44.0, 22.0], reference='absolute', speed_pct=80),
        hold(0.5),
        op('pose', joints=leg_joints('front_right'), angles_deg=[10.0, 48.0, 16.0], reference='absolute', speed_pct=min(100, speed + 10)),
        op('pose', joints=leg_joints('front_left'), angles_deg=[10.0, 48.0, 16.0], reference='absolute', speed_pct=min(100, speed + 10)),
        hold(0.4),
        *sit_brace_exit(70),
        face('stand'),
    ]


def prog_cowboy_lasso(cycles: int = 4, speed: int = 90):
    return [
        face('excited'),
        *sit_brace_enter(70),
        op('pose', joints=front_joints(),
           angles_deg=[-10.0, 28.0, 6.0, -48.0, 52.0, 26.0], reference='absolute', speed_pct=80),
        op('oscillate', joint='front_right_shoulder', amplitude_deg=24, cycles=cycles, speed_pct=speed),
        op('pose', joints=leg_joints('front_right'), angles_deg=[-10.0, 50.0, 28.0], reference='absolute', speed_pct=100),
        hold(0.5),
        op('pose', joints=leg_joints('front_right'), angles_deg=[-30.0, 22.0, -18.0], reference='absolute', speed_pct=90),
        hold(0.4),
        *sit_brace_exit(70),
        face('stand'),
    ]


def prog_typing_keyboard(cycles: int = 4, speed: int = 95):
    seq = [
        face('thinking'),
        *sit_brace_enter(70),
        op('pose', joints=front_joints(),
           angles_deg=[-16.0, 34.0, 12.0, -16.0, 34.0, 12.0], reference='absolute', speed_pct=80),
    ]
    for _ in range(cycles):
        seq.extend([
            op('pose', joints=['front_left_crank', 'front_right_crank'], angles_deg=[2.0, 18.0], reference='absolute', speed_pct=speed),
            op('pose', joints=['front_left_crank', 'front_right_crank'], angles_deg=[18.0, 2.0], reference='absolute', speed_pct=speed),
        ])
    seq.extend([*sit_brace_exit(70), face('stand')])
    return seq


def prog_sneeze():
    return [
        face('surprised'),
        op('body', translation_mm=[-2, 0, 1.5], rotation_deg=[0, -1.0, 0], legs=[], foot_offsets_mm=[], speed_pct=45),
        hold(0.35),
        op('body', translation_mm=[-2, 0, 1.5], rotation_deg=[0, -1.0, 0], legs=[], foot_offsets_mm=[], speed_pct=50),
        hold(0.35),
        op('body', translation_mm=[-2, 0, 1.5], rotation_deg=[0, -1.0, 0], legs=[], foot_offsets_mm=[], speed_pct=55),
        hold(0.45),
        face('excited'),
        op('body', translation_mm=[9, 0, -6.5], rotation_deg=[0, 6.0, 0], legs=[], foot_offsets_mm=[], speed_pct=100),
        hold(0.5),
        face('happy'),
        op('body', translation_mm=[-3, 0, 2.0], rotation_deg=[0, -3.0, 0], legs=[], foot_offsets_mm=[], speed_pct=55),
        face('stand'),
    ]


def prog_mime_box(speed: int = 70):
    return [
        face('surprised'),
        *sit_brace_enter(65),
        op('pose', joints=front_joints(), angles_deg=[-22.0, 48.0, 24.0, -22.0, 48.0, 24.0], reference='absolute', speed_pct=speed),
        hold(0.35),
        op('pose', joints=front_joints(), angles_deg=[-22.0, 28.0, 4.0, -22.0, 28.0, 4.0], reference='absolute', speed_pct=speed),
        hold(0.35),
        op('pose', joints=front_joints(), angles_deg=[-74.0, 38.0, 18.0, -74.0, 38.0, 18.0], reference='absolute', speed_pct=speed),
        hold(0.45),
        op('pose', joints=front_joints(), angles_deg=[-40.0, 54.0, 28.0, -40.0, 54.0, 28.0], reference='absolute', speed_pct=speed),
        hold(0.45),
        *sit_brace_exit(65),
        face('stand'),
    ]


def prog_opera_singer(speed: int = 55):
    return [
        face('love'),
        *sit_brace_enter(60),
        op('pose', joints=front_joints(), angles_deg=[16.0, 18.0, -20.0, 16.0, 18.0, -20.0], reference='absolute', speed_pct=speed),
        hold(0.5),
        face('excited'),
        op('pose', joints=front_joints(), angles_deg=[-74.0, 48.0, 26.0, -74.0, 48.0, 26.0], reference='absolute', speed_pct=speed, taper_deg=3),
        hold(1.2),
        *sit_brace_exit(60),
        face('bow'),
        op('body', translation_mm=[-5, 0, -2], rotation_deg=[0, 7, 0], legs=[], foot_offsets_mm=[], speed_pct=55, taper_deg=3),
        hold(0.7),
        op('body', translation_mm=[5, 0, 2], rotation_deg=[0, -7, 0], legs=[], foot_offsets_mm=[], speed_pct=55, taper_deg=3),
        face('stand'),
    ]


def prog_polite_bow(speed: int = 55, hold_s: float = 1.0):
    return [
        face('bow'),
        op('pose', joints=list(JOINTS),
           angles_deg=[0.0, 12.0, -68.0, 0.0, 12.0, -68.0, 0.0, -21.0, -28.0, 0.0, -21.0, -28.0],
           reference='absolute', speed_pct=speed, taper_deg=2),
        hold(hold_s),
        stand_pose(speed_pct=speed, taper_deg=2),
        face('stand'),
    ]


def prog_posture_hold(target: str = 'sit', speed: int = 55, hold_s: float = 0.8):
    if target == 'stand':
        return [
            face('stand'),
            op('stand'),
        ]
    if target == 'sit':
        return [
            face('sit'),
            op('pose', joints=list(JOINTS), angles_deg=list(SIT_ANGLES), reference='absolute', speed_pct=speed, taper_deg=2),
            hold(hold_s),
        ]
    if target == 'lay_down':
        return [
            face('lay_down'),
            op('pose', joints=list(JOINTS), angles_deg=list(CROUCH_ANGLES), reference='absolute', speed_pct=speed),
            op('pose', joints=list(JOINTS), angles_deg=list(LAY_DOWN_ANGLES), reference='absolute', speed_pct=speed, taper_deg=2),
            hold(hold_s),
        ]
    if target == 'dead':
        return [
            face('surprised'),
            op('pose', joints=list(JOINTS), angles_deg=list(CROUCH_ANGLES), reference='absolute', speed_pct=speed),
            face('dead'),
            op('pose', joints=list(JOINTS), angles_deg=list(LAY_DOWN_ANGLES), reference='absolute', speed_pct=min(85, speed + 5)),
            op('pose', joints=list(JOINTS), angles_deg=list(DEAD_ANGLES), reference='absolute', speed_pct=speed),
            hold(hold_s),
        ]
    if target == 'rest':
        return [
            face('rest'),
            op('pose', joints=list(JOINTS), angles_deg=list(REST_ANGLES), reference='absolute', speed_pct=speed, taper_deg=2),
            hold(hold_s),
        ]
    return [
        face('crouch'),
        op('pose', joints=list(JOINTS), angles_deg=list(CROUCH_ANGLES), reference='absolute', speed_pct=speed, taper_deg=2),
        hold(hold_s),
    ]


def prog_seated_gesture_chain(gesture: str = 'wave', side: str = 'right', end_pose: str = 'sit', speed: int = 70):
    leg = f'front_{side}'
    seq = [
        face('sit'),
        op('pose', joints=list(JOINTS), angles_deg=list(SIT_ANGLES), reference='absolute', speed_pct=60, taper_deg=2),
        hold(0.3),
    ]
    if gesture == 'wave':
        seq.extend([
            face('wave'),
            op('pose', joints=leg_joints(leg), angles_deg=[-55.0, 46.0, 14.0], reference='absolute', speed_pct=speed),
            op('oscillate', joint=f'{leg}_shoulder', amplitude_deg=26, cycles=3, speed_pct=speed),
        ])
    elif gesture == 'point':
        seq.extend([
            face('point'),
            op('pose', joints=leg_joints(leg), angles_deg=[-14.0, 46.0, 28.0], reference='absolute', speed_pct=speed),
            hold(0.8),
        ])
    elif gesture == 'clap':
        seq.extend([
            face('celebrate'),
            op('pose', joints=front_joints(), angles_deg=[-34.0, 32.0, 18.0, -34.0, 32.0, 18.0], reference='absolute', speed_pct=speed),
            *[a for _ in range(3) for a in (
                op('pose', joints=['front_left_shoulder', 'front_right_shoulder'], angles_deg=[12.0, 12.0], reference='absolute', speed_pct=85),
                op('pose', joints=['front_left_shoulder', 'front_right_shoulder'], angles_deg=[-38.0, -38.0], reference='absolute', speed_pct=85),
            )],
        ])
    else:
        seq.extend([
            face('listening'),
            op('pose', joints=leg_joints(leg), angles_deg=[-48.0, 48.0, 22.0], reference='absolute', speed_pct=speed),
            hold(0.65),
        ])
    if end_pose == 'lay_down':
        seq.extend(prog_posture_hold('lay_down', 55, 0.8))
    elif end_pose == 'stand':
        seq.extend([stand_pose(60), face('stand')])
    else:
        seq.extend([
            op('pose', joints=list(JOINTS), angles_deg=list(SIT_ANGLES), reference='absolute', speed_pct=65, taper_deg=2),
            face('sit'),
            hold(0.4),
        ])
    return seq


def prog_party_collapse(ending: str = 'dead', style: str = 'party', speed: int = 85):
    seq = [face('celebrate' if style == 'party' else 'dance')]
    if style == 'headbang':
        seq.extend([
            stand_pose(70),
            *[a for _ in range(3) for a in (
                op('pose', joints=front_joints(), angles_deg=[0.0, -21.0, -22.0, 0.0, -21.0, -22.0], reference='absolute', speed_pct=speed),
                op('pose', joints=front_joints(), angles_deg=[0.0, 14.0, -8.0, 0.0, 14.0, -8.0], reference='absolute', speed_pct=speed),
            )],
        ])
    else:
        seq.extend([
            stand_pose(70),
            *[a for _ in range(3) for a in (
                op('body', translation_mm=[2, 6, -2], rotation_deg=[-3, 1, 4], legs=[], foot_offsets_mm=[], speed_pct=speed),
                op('body', translation_mm=[-4, -12, 0], rotation_deg=[6, -2, -8], legs=[], foot_offsets_mm=[], speed_pct=speed),
                op('body', translation_mm=[2, 6, 2], rotation_deg=[-3, 1, 4], legs=[], foot_offsets_mm=[], speed_pct=speed),
            )],
            *prog_wave_hand('right', cycles=2, speed=speed, quick=True)[1:-1],
            stand_pose(65),
        ])
    # Dizzy closed-chain wobble before collapsing into held terminal posture
    seq.extend([
        face('confused'),
        op('body', translation_mm=[0, 5, -2], rotation_deg=[-3, 1.5, 4], legs=[], foot_offsets_mm=[], speed_pct=45),
        op('body', translation_mm=[0, -5, 2], rotation_deg=[3, -1.5, -4], legs=[], foot_offsets_mm=[], speed_pct=40),
    ])
    if ending == 'lay_down':
        seq.extend([
            face('sleepy'),
            op('pose', joints=list(JOINTS), angles_deg=list(CROUCH_ANGLES), reference='absolute', speed_pct=45),
            face('lay_down'),
            op('pose', joints=list(JOINTS), angles_deg=list(LAY_DOWN_ANGLES), reference='absolute', speed_pct=45, taper_deg=2),
            hold(1.0),
        ])
    else:
        seq.extend([
            face('dead'),
            op('pose', joints=list(JOINTS), angles_deg=list(LAY_DOWN_ANGLES), reference='absolute', speed_pct=70),
            op('pose', joints=list(JOINTS), angles_deg=list(DEAD_ANGLES), reference='absolute', speed_pct=65),
            hold(1.0),
        ])
    return seq


def prog_dead_revive(ending: str = 'celebrate'):
    seq = [
        face('dead'),
        op('pose', joints=list(JOINTS), angles_deg=list(LAY_DOWN_ANGLES), reference='absolute', speed_pct=65),
        op('pose', joints=list(JOINTS), angles_deg=list(DEAD_ANGLES), reference='absolute', speed_pct=65),
        hold(1.4),
        face('surprised'),
        op('pose', joints=list(JOINTS), angles_deg=list(CROUCH_ANGLES), reference='absolute', speed_pct=80),
        stand_pose(85),
    ]
    if ending == 'stretch':
        seq.extend(prog_full_body_stretch(55, 1.2))
    elif ending == 'wave':
        seq.extend(prog_wave_hand('right', 2, 80, quick=True))
    else:
        seq.extend([
            face('celebrate'),
            op('pose', joints=list(JOINTS), angles_deg=[0.0, 12.0, -14.0] * 4, reference='absolute', speed_pct=85),
            hold(0.4),
            stand_pose(70),
            face('happy'),
        ])
    return seq


def prog_pushups(reps: int = 3, speed: int = 70):
    """Symmetric 4-leg push-ups matching V2 pushup kinematics (sh=0, zero shoulder scrub), ending in Stand."""
    plank = [0.0, -17.66, -21.02, 0.0, -17.66, -21.02, 0.0, 23.81, -32.8, 0.0, 23.81, -32.8]
    dip = [0.0, -6.8, 30.23, 0.0, -6.8, 30.23, 0.0, -8.63, 31.57, 0.0, -8.63, 31.57]
    press_spd = min(95, speed + 5)
    return [
        face('pushup'),
        stand_pose(speed_pct=speed),
        op('pose', joints=list(JOINTS), angles_deg=plank, reference='absolute', speed_pct=speed),
        *[a for _ in range(reps) for a in (
            op('pose', joints=list(JOINTS), angles_deg=dip, reference='absolute', speed_pct=speed, taper_deg=2),
            hold(0.2),
            op('pose', joints=list(JOINTS), angles_deg=plank, reference='absolute', speed_pct=press_spd, taper_deg=2),
        )],
        stand_pose(speed_pct=speed),
        face('stand'),
    ]


def prog_squats(reps: int = 3, speed: int = 70):
    """Symmetric 4-leg squats using DEEP_SQUAT_ANGLES (sh=0, zero shoulder scrub), ending in Stand."""
    press_spd = min(95, speed + 5)
    return [
        face('pushup'),
        stand_pose(speed_pct=speed),
        *[a for _ in range(reps) for a in (
            op('pose', joints=list(JOINTS), angles_deg=list(DEEP_SQUAT_ANGLES), reference='absolute', speed_pct=speed, taper_deg=2),
            hold(0.2),
            stand_pose(speed_pct=press_spd, taper_deg=2),
        )],
        face('stand'),
    ]


def prog_posture_transition_chain(first: str = 'bow', final_pose: str = 'sit'):
    seq = []
    if first == 'bow':
        seq.extend(prog_polite_bow(55, 0.8)[:-1])
    elif first == 'stretch':
        seq.extend(prog_full_body_stretch(55, 1.2)[:-1])
    elif first == 'wave':
        seq.extend(prog_wave_hand('right', 2, 75, quick=True)[:-1])
    else:
        seq.extend(prog_salsa_dance(2, 80)[:-1])
    seq.extend(prog_posture_hold(final_pose, 55, 0.8))
    return seq


# ---------------------------------------------------------------------------
# Complete 60-Family Curriculum Generator (Train + Disjoint Evaluation)
# ---------------------------------------------------------------------------

def build_curriculum_splits(discarded_ids: set[str] | None = None, *, wire_format: str = COMPACT_FORMAT):
    """Return (train_rows, eval_rows) verified against V2 FK/bounds.

    Pure locomotion (`walk_locomotion`) is intentionally excluded because Microduck
    (`move_body`) is the single authoritative owner of robot locomotion.
    """
    discarded_ids = discarded_ids or set()
    specs: list[tuple[str, list[tuple[str, list[dict]]], tuple[str, list[dict]]]] = []

    # --- Pillar 1: Limb, Side & Joint Mastery (16 families) ---
    specs.append(('raise_right_hand', [
        ('paw', prog_raise_hand('right', 'standing', 70)),
        ('give paw', prog_raise_hand('right', 'standing', 70)),
        ('Give me your paw.', prog_raise_hand('right', 'standing', 70)),
        ('Can you raise your right paw?', prog_raise_hand('right', 'standing', 70)),
        ('Raise your right hand.', prog_raise_hand('right', 'standing', 70)),
        ('Raise your right paw.', prog_raise_hand('right', 'standing', 70)),
        ('Please raise your right paw.', prog_raise_hand('right', 'standing', 70)),
        ('Please raise one hand.', prog_raise_hand('right', 'standing', 70)),
        ('Lift your right front paw up and put it back down.', prog_raise_hand('right', 'standing', 70)),
        ('Can you raise your right hand for a moment, then stand?', prog_raise_hand('right', 'standing', 70, 1.0)),
        ('Sit back and put your right arm up high.', prog_raise_hand('right', 'seated', 75)),
        ('Slowly raise your right hand and lower it gently.', prog_raise_hand('right', 'standing', 35, 1.0)),
        ('Quickly shoot your right hand up!', prog_raise_hand('right', 'standing', 95, 0.5)),
    ], ('Hold up your right hand and then return to standing.', prog_raise_hand('right', 'standing', 70))))

    specs.append(('raise_left_hand', [
        ('Raise your left hand.', prog_raise_hand('left', 'standing', 70)),
        ('Raise your left paw.', prog_raise_hand('left', 'standing', 70)),
        ('Please raise your left paw.', prog_raise_hand('left', 'standing', 70)),
        ('Lift your left front paw.', prog_raise_hand('left', 'standing', 70)),
        ('Raise your left hand, hold it briefly, and put it back down.', prog_raise_hand('left', 'standing', 70, 1.0)),
        ('Sit back and put your left arm up high.', prog_raise_hand('left', 'seated', 75)),
        ('Gently lift your left hand slowly.', prog_raise_hand('left', 'standing', 35, 0.9)),
        ('Snap your left hand up fast!', prog_raise_hand('left', 'standing', 95, 0.5)),
    ], ('Lift up your left arm and finish standing.', prog_raise_hand('left', 'standing', 70))))

    specs.append(('raise_both_hands', [
        ('Raise both hands in the air!', prog_raise_hand('both', 'seated', 75)),
        ('Raise both front paws in the air!', prog_raise_hand('both', 'seated', 75)),
        ('Put your hands up!', prog_raise_hand('both', 'seated', 75, 1.0)),
        ('Stick em up! Lift both front paws.', prog_raise_hand('both', 'seated', 80, 0.9)),
        ('Sit back and reach both arms up toward the ceiling.', prog_raise_hand('both', 'seated', 75, 1.1)),
        ('Throw both hands up in victory and finish standing.', prog_raise_hand('both', 'seated', 85, 0.8)),
    ], ('Lift both of your front hands up high, then stand.', prog_raise_hand('both', 'seated', 75))))

    specs.append(('wave_right_hand', [
        ('Please wave.', prog_wave_hand('right', 3, 75, quick=True)),
        ('Wave hello!', prog_wave_hand('right', 3, 75, quick=True)),
        ('Give me a wave.', prog_wave_hand('right', 3, 75, quick=True)),
        ('Wave!', prog_wave_hand('right', 3, 75, quick=True)),
        ('Say hi and wave.', prog_wave_hand('right', 3, 75, quick=True)),
        ('Wave goodbye!', prog_wave_hand('right', 3, 75, quick=True)),
        ('Wave with your right hand.', prog_wave_hand('right', 3, 75, quick=True)),
        ('Wave hello using your right paw.', prog_wave_hand('right', 3, 75, quick=True)),
        ('Give a quick wave with your right arm.', prog_wave_hand('right', 2, 85, quick=True)),
        ('Sit and wave your right hand five times.', prog_wave_hand('right', 5, 75, quick=False)),
        ('Wave goodbye slowly with your right hand.', prog_wave_hand('right', 3, 35, quick=True)),
    ], ('Say hi by waving your right hand.', prog_wave_hand('right', 3, 75, quick=True))))

    specs.append(('wave_left_hand', [
        ('Wave with your left hand.', prog_wave_hand('left', 3, 75, quick=True)),
        ('Wave hello using your left paw.', prog_wave_hand('left', 3, 75, quick=True)),
        ('Wave your left paw at me twice.', prog_wave_hand('left', 2, 75, quick=True)),
        ('Sit and wave your left hand five times.', prog_wave_hand('left', 5, 75, quick=False)),
        ('Gently wave your left arm slowly.', prog_wave_hand('left', 3, 35, quick=True)),
    ], ('Say hi by waving your left hand.', prog_wave_hand('left', 3, 75, quick=True))))

    specs.append(('wave_both_hands', [
        ('Wave hello with both hands!', prog_wave_hand('both', 3, 80)),
        ('Do a big two-handed wave to the crowd.', prog_wave_hand('both', 4, 85)),
        ('Sit back and wave both arms together.', prog_wave_hand('both', 3, 75)),
        ('Wave goodbye with both front paws.', prog_wave_hand('both', 2, 75)),
    ], ('Wave both of your hands enthusiastically.', prog_wave_hand('both', 3, 80))))

    specs.append(('point_right', [
        ('Point forward with your right hand.', prog_point('right', 'forward', 65)),
        ('Point off to the right.', prog_point('right', 'side', 65)),
        ('Point across your body with your right paw.', prog_point('right', 'across', 65)),
        ('Extend your right arm to point straight ahead.', prog_point('right', 'forward', 70)),
    ], ('Use your right arm to point straight ahead.', prog_point('right', 'forward', 65))))

    specs.append(('point_left', [
        ('Point forward with your left hand.', prog_point('left', 'forward', 65)),
        ('Point over to your left side.', prog_point('left', 'side', 65)),
        ('Point across your body with your left paw.', prog_point('left', 'across', 65)),
        ('Extend your left arm to point straight ahead.', prog_point('left', 'forward', 70)),
    ], ('Use your left arm to point straight ahead.', prog_point('left', 'forward', 65))))

    specs.append(('salute_right_hand', [
        ('Give me a crisp salute with your right hand.', prog_salute('right', 1, 75)),
        ('Salute with your right hand.', prog_salute('right', 1, 70)),
        ('Salute twice with your right paw.', prog_salute('right', 2, 75)),
        ('Reporting for duty! Snap a sharp right-hand salute.', prog_salute('right', 1, 90)),
    ], ('Perform a military salute with your right hand.', prog_salute('right', 1, 75))))

    specs.append(('salute_left_hand', [
        ('Salute with your left hand.', prog_salute('left', 1, 70)),
        ('Give me a crisp salute with your left hand.', prog_salute('left', 1, 75)),
        ('Salute twice with your left paw.', prog_salute('left', 2, 75)),
        ('Give a slow respectful salute with your left arm.', prog_salute('left', 1, 40)),
    ], ('Perform a military salute with your left hand.', prog_salute('left', 1, 75))))

    specs.append(('tap_right_paw', [
        ('Tap your right front paw once.', prog_tap_paw('front_right', 1, 75)),
        ('Tap your right paw twice.', prog_tap_paw('front_right', 2, 75)),
        ('Count to five by tapping your right paw five times.', prog_tap_paw('front_right', 5, 80)),
        ('Tap your back right foot twice.', prog_tap_paw('rear_right', 2, 70)),
    ], ('Tap your right front paw three times.', prog_tap_paw('front_right', 3, 75))))

    specs.append(('tap_left_paw', [
        ('Tap your left front paw once.', prog_tap_paw('front_left', 1, 75)),
        ('Tap your left paw twice.', prog_tap_paw('front_left', 2, 75)),
        ('Tap your left front foot three times.', prog_tap_paw('front_left', 3, 75)),
        ('Tap your rear left paw three times.', prog_tap_paw('rear_left', 3, 70)),
    ], ('Tap your left front paw two times.', prog_tap_paw('front_left', 2, 75))))

    specs.append(('hand_circle', [
        ('Trace a circle with your left paw.', prog_hand_circle('left', 2, 75)),
        ('Draw a circle in the air with your right hand.', prog_hand_circle('right', 2, 75)),
        ('Spin your left hand in three circles.', prog_hand_circle('left', 3, 80)),
        ('Make one smooth circle in the air with your right arm.', prog_hand_circle('right', 1, 60)),
    ], ('Trace two circles in front of you with your right paw.', prog_hand_circle('right', 2, 75))))

    specs.append(('beckon_come_here', [
        ('Beckon me over using your left paw.', prog_beckon('left', 3, 70)),
        ('Motion for me to come closer with your right hand.', prog_beckon('right', 3, 70)),
        ('Wave me toward you with your left hand.', prog_beckon('left', 3, 70)),
        ('Do a "come here" gesture with your right paw.', prog_beckon('right', 2, 75)),
    ], ('Gesture "come here" with your right arm.', prog_beckon('right', 3, 70))))

    specs.append(('high_five', [
        ('Give me a high five!', prog_high_five('right', 80)),
        ('High five with your left paw!', prog_high_five('left', 80)),
        ('High five with your right hand!', prog_high_five('right', 80)),
        ('High five with your left hand!', prog_high_five('left', 80)),
        ('Up top! Give me a double high five!', prog_high_five('both', 80)),
    ], ('Put your right paw up for a high five.', prog_high_five('right', 80))))

    specs.append(('fist_bump', [
        ('Bump fists with your left hand.', prog_fist_bump('left', 75)),
        ('Fist bump with your right paw!', prog_fist_bump('right', 80)),
        ('Fist bump with your left paw!', prog_fist_bump('left', 80)),
        ('Give me a fist bump.', prog_fist_bump('right', 75)),
    ], ('Offer a friendly fist bump with your right hand.', prog_fist_bump('right', 75))))

    specs.append(('shake_hands', [
        ('shake hands', prog_shake_hands('right', 3, 65)),
        ('shake paw', prog_shake_hands('right', 3, 65)),
        ('Offer your right paw to shake hands.', prog_shake_hands('right', 3, 65)),
        ('Shake hands with your left paw.', prog_shake_hands('left', 3, 65)),
        ('Shake my hand with your left hand.', prog_shake_hands('left', 3, 65)),
        ('Shake my hand.', prog_shake_hands('right', 3, 65)),
    ], ('Extend your right paw for a handshake.', prog_shake_hands('right', 3, 65))))

    specs.append(('clapping_applause', [
        ('Clap your hands!', prog_clapping(4, 80)),
        ('Give a round of applause!', prog_clapping(5, 85)),
        ('Clap three times happily.', prog_clapping(3, 75)),
        ('Bravo! Applaud enthusiastically!', prog_clapping(6, 90)),
    ], ('Sit back and clap your front paws four times.', prog_clapping(4, 80))))

    specs.append(('rear_leg_kick', [
        ('Kick your back left leg.', prog_rear_kick('left', 2, 75)),
        ('Kick back with your right hind leg.', prog_rear_kick('right', 2, 75)),
        ('Give one quick kick backward with your rear left foot.', prog_rear_kick('left', 1, 85)),
        ('Give one quick kick backward with your rear right foot.', prog_rear_kick('right', 1, 85)),
        ('Do a donkey kick alternating your back legs.', prog_rear_kick('both_alt', 1, 80)),
    ], ('Kick backward twice with your left hind leg.', prog_rear_kick('left', 2, 75))))

    specs.append(('scratch_and_swat', [
        ('Scratch behind your ear like a dog.', prog_scratch_ear('right', 4, 80)),
        ('Scratch an itch with your back left leg.', prog_scratch_ear('left', 4, 80)),
        ('Swat at an imaginary fly with your right paw.', prog_swat_fly('right', 3, 85)),
        ('Bat at a dangling string with your left paw.', prog_swat_fly('left', 3, 85)),
        ('Stretch your right arm across to the left, then your left arm across to the right.',
         [*prog_cross_reach('right', 65)[:-1], *prog_cross_reach('left', 65)[1:]]),
    ], ('Act like you have an itchy ear and scratch it with your right hind leg.', prog_scratch_ear('right', 4, 80))))

    specs.append(('direct_joint_control', [
        ('Lift and abduct your front right shoulder outward by 25 degrees, then return to stand.',
         [stand_pose(speed_pct=60),
          weight_shift_for('front_right', 60)[0],
          op('feet', legs=['front_right'], offsets_mm=[[14, -10, 32]], speed_pct=60),
          op('move', joint='front_right_shoulder', angle_deg=-25, reference='current', speed_pct=50),
          hold(0.4),
          op('move', joint='front_right_shoulder', angle_deg=25, reference='current', speed_pct=50),
          stand_pose(speed_pct=60)]),
        ('Lift and abduct your front left shoulder outward by 25 degrees, then return to stand.',
         [stand_pose(speed_pct=60),
          weight_shift_for('front_left', 60)[0],
          op('feet', legs=['front_left'], offsets_mm=[[14, 10, 32]], speed_pct=60),
          op('move', joint='front_left_shoulder', angle_deg=-25, reference='current', speed_pct=50),
          hold(0.4),
          op('move', joint='front_left_shoulder', angle_deg=25, reference='current', speed_pct=50),
          stand_pose(speed_pct=60)]),
        ('Oscillate the front right crank 3 times by 15 degrees at 70 percent speed.',
         [stand_pose(speed_pct=65),
          weight_shift_for('front_right', 65)[0],
          op('feet', legs=['front_right'], offsets_mm=[[14, -10, 32]], speed_pct=65),
          op('oscillate', joint='front_right_crank', amplitude_deg=15, cycles=3, speed_pct=70),
          stand_pose(speed_pct=65)]),
        ('Unload your rear left leg and oscillate the rear left shoulder twice by 12 degrees.',
         [stand_pose(speed_pct=60),
          weight_shift_for('rear_left', 60)[0],
          op('feet', legs=['rear_left'], offsets_mm=[[24, 10, 28]], speed_pct=60),
          op('oscillate', joint='rear_left_shoulder', amplitude_deg=12, cycles=2, speed_pct=50),
          stand_pose(speed_pct=60)]),
        ('Sit back and wiggle both front shoulders outward and back together.',
         [stand_pose(speed_pct=65),
          *sit_brace_enter(65),
          op('pose', joints=front_joints(), angles_deg=[-42.0, 36.0, 14.0, -42.0, 36.0, 14.0], reference='absolute', speed_pct=65),
          op('pose', joints=front_joints(), angles_deg=[-12.0, 36.0, 14.0, -12.0, 36.0, 14.0], reference='absolute', speed_pct=65),
          *sit_brace_exit(65)]),
        ('Sit back, flex both front cranks forward by 18 degrees at 80 percent speed, hold half a second, then return.',
         [stand_pose(speed_pct=65),
          *sit_brace_enter(65),
          op('pose', joints=['front_left_crank', 'front_right_crank'], angles_deg=[18.0, 18.0], reference='current', speed_pct=80),
          hold(0.5),
          op('pose', joints=['front_left_crank', 'front_right_crank'], angles_deg=[-18.0, -18.0], reference='current', speed_pct=80),
          *sit_brace_exit(65)]),
    ], ('Unload your front left leg and oscillate the front left crank 2 times by 14 degrees at 60 percent speed.',
        [stand_pose(speed_pct=60),
         weight_shift_for('front_left', 60)[0],
         op('feet', legs=['front_left'], offsets_mm=[[14, 10, 32]], speed_pct=60),
         op('oscillate', joint='front_left_crank', amplitude_deg=14, cycles=2, speed_pct=60),
         stand_pose(speed_pct=60)])))

    # --- Pillar 2: Attitude, Gaze, Postures & Emotional Reactions (11 families) ---
    specs.append(('look_directions', [
        ('Look up at the ceiling.', prog_look('up', 55, 0.9)),
        ('Look down at the floor.', prog_look('down', 55, 0.9)),
        ('Look to your left.', prog_look('left', 60, 0.8)),
        ('Look over to your right.', prog_look('right', 60, 0.8)),
        ('Look left, then look right, scanning the room.', prog_look('scan', 60)),
    ], ('Tilt your gaze upward to look at the sky, then level out.', prog_look('up', 55, 0.9))))

    specs.append(('head_tilt_curious', [
        ('Tilt your head curiously to the right.', prog_head_tilt('right', 1, 55)),
        ('Cock your head to the left like you are listening.', prog_head_tilt('left', 1, 55)),
        ('Tilt your head side to side like a confused puppy.', prog_head_tilt('both', 2, 60)),
        ('Give me a puzzled head tilt.', prog_head_tilt('right', 1, 50)),
    ], ('Tilt your body curiously side to side twice.', prog_head_tilt('both', 2, 60))))

    specs.append(('peek_around_corner', [
        ('Peek around the right corner and duck back.', prog_peek_corner('right', 60)),
        ('Peek out to the left, look, and pull back.', prog_peek_corner('left', 60)),
        ('Play shy peekaboo to the right.', prog_peek_corner('right', 55)),
        ('Sneak a quick peek around the left side.', prog_peek_corner('left', 70)),
    ], ('Lean out to peek around the right edge, then pull back quickly.', prog_peek_corner('right', 65))))

    specs.append(('lean_attitudes', [
        ('Lean forward to listen closely.', prog_lean_attitude('forward', 55)),
        ('Lean back in surprise!', prog_lean_attitude('back', 80)),
        ('Whoa! Recoil backward like something startled you.', prog_lean_attitude('back', 90)),
        ('Sway your body weight left and right.', prog_lean_attitude('side_to_side', 60)),
        ('wiggle', prog_lean_attitude('side_to_side', 75)),
    ], ('Lean closer toward me attentively, then return to center.', prog_lean_attitude('forward', 55))))

    specs.append(('tiptoe_and_sneak', [
        ('Stand up as tall as you can on your tiptoes!', prog_tiptoe_tall(55)),
        ('Rise up tall and proud, then settle back to normal height.', prog_tiptoe_tall(60)),
        ('Crouch low like you are sneaking quietly.', prog_sneak_prowl(35)),
        ('Get into a stealthy prowl and look left and right.', prog_sneak_prowl(40)),
    ], ('Stretch up tall on all four legs, hold for a second, and settle.', prog_tiptoe_tall(55))))

    specs.append(('full_body_stretch', [
        ('Perform a whole-body stretch.', prog_full_body_stretch(50, 1.5)),
        ('stretch', prog_full_body_stretch(50, 1.5)),
        ('Show me your stretch.', prog_full_body_stretch(50, 1.5)),
        ('Please stretch.', prog_full_body_stretch(50, 1.5)),
        ('Stand up, stretch, and finish standing.', prog_full_body_stretch(50, 1.5)),
        ('Extend your front arms, hold, stretch all the way out, and return to stand.', prog_full_body_stretch(50, 1.5)),
        ('Do a big morning stretch!', prog_full_body_stretch(50, 1.5)),
    ], ('Extend both front arms forward, stretch them to full reach, and finish standing.',
        prog_full_body_stretch(50, 1.5))))

    specs.append(('pushups_and_squats', [
        ('pushup', prog_pushups(2, 70)),
        ('pushups', prog_pushups(3, 70)),
        ('push-up', prog_pushups(1, 70)),
        ('push-ups', prog_pushups(3, 70)),
        ('Do a push-up.', prog_pushups(1, 70)),
        ('Can you do a couple of push-ups?', prog_pushups(2, 70)),
        ('Do a couple of push-ups.', prog_pushups(2, 70)),
        ('Do two push-ups!', prog_pushups(2, 75)),
        ('Please do a few push-ups.', prog_pushups(3, 70)),
        ('Give me five push-ups!', prog_pushups(5, 75)),
        ('squat', prog_squats(2, 70)),
        ('Do some squats.', prog_squats(3, 70)),
    ], ('Do three crisp push-ups and finish standing.', prog_pushups(3, 70))))

    specs.append(('yes_and_no_gestures', [
        ('Say yes without speaking.', prog_yes_no('yes', 3, 75)),
        ('nod', prog_yes_no('yes', 3, 75)),
        ('Nod enthusiastically three times!', prog_yes_no('yes', 3, 85)),
        ('Shake your head no.', prog_yes_no('no', 3, 75)),
        ('Refuse emphatically—no way!', prog_yes_no('no', 4, 90)),
        ('Give one slow affirmative nod.', prog_yes_no('yes', 1, 45)),
    ], ('Gesture "no" by shaking left and right three times.', prog_yes_no('no', 3, 75))))

    specs.append(('shiver_freezing', [
        ('Act like you are freezing cold!', prog_shiver_cold(4, 90)),
        ('Brrr! Shiver and tremble.', prog_shiver_cold(5, 95)),
        ('Tremble like you are scared.', prog_shiver_cold(4, 90)),
        ('Huddle down and shiver from the cold.', prog_shiver_cold(4, 85)),
    ], ('Pretend it is snowing and shiver in place.', prog_shiver_cold(4, 90))))

    specs.append(('laugh_and_sigh', [
        ('Laugh out loud with your whole body!', prog_laugh_giggle(4, 85)),
        ('Giggle happily!', prog_laugh_giggle(3, 80)),
        ('Let out a big exhausted sigh and slump down.', prog_sigh_slump(35)),
        ('Act bored and tired, like you are yawning.', prog_sigh_slump(30)),
    ], ('Chuckle and bounce like you just heard a funny joke.', prog_laugh_giggle(4, 85))))

    specs.append(('stop_and_faces', [
        ('Stop moving immediately!', [op('stop')]),
        ('Freeze right where you are!', [op('stop')]),
        ('Halt!', [op('stop')]),
        ('Make a happy face.', [face('happy')]),
        ('Look angry.', [face('angry')]),
        ('Show me a loving heart-eyes expression.', [face('love')]),
        ('Put on a thinking face.', [face('thinking')]),
        ('Show a sleepy face.', [face('sleepy')]),
    ], ('Stop all body motion now.', [op('stop')])))

    # --- Pillar 3: Expressive Choreography (pure locomotion is owned by Microduck) ---
    specs.append(('pace_and_patrol', [
        ('Pace back and forth like you are deep in thought.', prog_pace_patrol('pace', 65)),
        ('Walk a small patrol square around the floor.', prog_pace_patrol('square', 70)),
        ('Nervously pace around and come back to standing.', prog_pace_patrol('pace', 80)),
    ], ('Patrol in a four-sided square and finish standing.', prog_pace_patrol('square', 70))))

    specs.append(('walk_and_greet', [
        ('Walk up to me and wave hello with your right hand.', prog_walk_and_greet('wave', 70)),
        ('Step forward and give a polite bow.', prog_walk_and_greet('bow', 70)),
        ('Come over here and wave hi!', prog_walk_and_greet('wave', 75)),
        ('Walk forward to the front of the stage and take a bow.', prog_walk_and_greet('bow', 65)),
    ], ('Approach forward a few steps, then wave your right paw.', prog_walk_and_greet('wave', 70))))

    specs.append(('zoomies_and_tippy_taps', [
        ('Do happy tippy-taps in place!', prog_happy_zoomies('tippy_taps')),
        ('Tap your feet excitedly like dinner is ready!', prog_happy_zoomies('tippy_taps')),
        ('Do excited puppy zoomies!', prog_happy_zoomies('zoomies')),
        ('Run around in a burst of excitement and celebrate!', prog_happy_zoomies('zoomies')),
    ], ('Patter your paws rapidly in excited tippy-taps.', prog_happy_zoomies('tippy_taps'))))

    specs.append(('moonwalk_dance', [
        ('Do the moonwalk!', prog_moonwalk(3, 75)),
        ('Moonwalk backward like Michael Jackson.', prog_moonwalk(3, 80)),
        ('Glide backward in a smooth moonwalk.', prog_moonwalk(2, 70)),
        ('Show me your best moonwalk dance move.', prog_moonwalk(3, 75)),
    ], ('Perform a two-cycle backward moonwalk and stand.', prog_moonwalk(2, 75))))

    specs.append(('salsa_dance', [
        ('dance', prog_salsa_dance(3, 80)),
        ('Please dance.', prog_salsa_dance(3, 80)),
        ('Do a little dance.', prog_salsa_dance(3, 80)),
        ('Dance salsa!', prog_salsa_dance(3, 80)),
        ('Do a spicy Latin salsa dance step.', prog_salsa_dance(3, 85)),
        ('Sway your hips and tap your feet to a salsa rhythm.', prog_salsa_dance(2, 75)),
        ('Show me some salsa dancing!', prog_salsa_dance(3, 80)),
    ], ('Perform a lively salsa dance routine.', prog_salsa_dance(3, 80))))

    specs.append(('macarena_dance', [
        ('Do the Macarena!', prog_macarena_dance(2, 75)),
        ('Dance the Macarena!', prog_macarena_dance(2, 80)),
        ('Hey Macarena! Do the arm choreography and hip shimmy.', prog_macarena_dance(1, 75)),
        ('Perform the classic Macarena party dance.', prog_macarena_dance(2, 75)),
    ], ('Show me the Macarena dance and finish standing.', prog_macarena_dance(2, 75))))

    specs.append(('disco_dance', [
        ('Do a disco dance!', prog_disco_dance(3, 80)),
        ('Point to the sky like Saturday Night Fever!', prog_disco_dance(3, 85)),
        ('Boogie down with a classic 70s disco finger point!', prog_disco_dance(4, 85)),
        ('Give me some groovy disco moves.', prog_disco_dance(3, 80)),
    ], ('Dance disco by pointing high and across your hip.', prog_disco_dance(3, 80))))

    specs.append(('robot_poplock', [
        ('Do the robot dance!', prog_robot_poplock(95)),
        ('Pop and lock like a classic mechanical robot.', prog_robot_poplock(95)),
        ('Dance with sharp robotic ticks and freezes.', prog_robot_poplock(90)),
        ('Show me your pop-and-lock breakdance moves!', prog_robot_poplock(95)),
    ], ('Perform a crisp mechanical robot dance routine.', prog_robot_poplock(95))))

    specs.append(('headbang_rock', [
        ('Headbang to heavy metal music!', prog_headbang_rock(4, 95)),
        ('Rock out and bang your head!', prog_headbang_rock(5, 95)),
        ('Get in a wide power stance and headbang!', prog_headbang_rock(4, 90)),
    ], ('Headbang energetically four times and return to stand.', prog_headbang_rock(4, 95))))

    # --- Pillar 4: Theatrical Acting, Absurd Mimes & Impressions (23 families) ---
    specs.append(('hamlet_scene', [
        ('Play a scene in Hamlet.', prog_hamlet_scene(55)),
        ('Act out Hamlet holding Yorick\'s skull.', prog_hamlet_scene(55)),
        ('Perform "To be, or not to be" from Shakespeare\'s Hamlet.', prog_hamlet_scene(50)),
        ('Do a dramatic Shakespearean monologue like Hamlet, then take a bow.', prog_hamlet_scene(55)),
        ('Alas, poor Yorick! Act out the graveyard scene in Hamlet.', prog_hamlet_scene(55)),
    ], ('Perform a dramatic scene from Hamlet holding an imaginary skull and finish with a bow.', prog_hamlet_scene(55))))

    specs.append(('knead_bread', [
        ('Act like you are kneading a loaf of bread.', prog_knead_bread(3, 70)),
        ('Pretend to knead bread dough on a counter.', prog_knead_bread(3, 70)),
        ('Mime a baker kneading pizza dough with both paws.', prog_knead_bread(4, 75)),
        ('Knead a batch of sourdough bread.', prog_knead_bread(3, 65)),
        ('Make biscuits like a cat kneading a blanket.', prog_knead_bread(4, 55)),
    ], ('Pretend you are a baker kneading a fresh loaf of bread.', prog_knead_bread(3, 70))))

    specs.append(('sprinkler_dance', [
        ('Do the sprinkler dance!', prog_sprinkler_dance('right', 2, 80)),
        ('Dance the sprinkler!', prog_sprinkler_dance('right', 2, 85)),
        ('Do the lawn sprinkler dance move with your left arm.', prog_sprinkler_dance('left', 2, 80)),
        ('Bust out the cheesy wedding sprinkler dance!', prog_sprinkler_dance('right', 3, 85)),
        ('Put one paw behind your head and do the sprinkler!', prog_sprinkler_dance('right', 2, 80)),
    ], ('Perform the sprinkler dance move and return to standing.', prog_sprinkler_dance('right', 2, 80))))

    specs.append(('frog_impression', [
        ('Pretend you are a frog.', prog_frog_impression(2, 85)),
        ('Act like a frog hopping around!', prog_frog_impression(2, 90)),
        ('Ribbit! Do a frog impression.', prog_frog_impression(2, 85)),
        ('Squat low and hop like a bullfrog.', prog_frog_impression(3, 90)),
        ('Give me one big frog hop.', prog_frog_impression(1, 85)),
    ], ('Impersonate a frog crouching and hopping twice.', prog_frog_impression(2, 85))))

    specs.append(('imaginary_drum_set', [
        ('Play an imaginary drum set!', prog_drum_set(3, 90)),
        ('Do an epic air-drum solo!', prog_drum_set(4, 95)),
        ('Pretend you are a rock drummer hitting the snare, toms, and crash cymbal.', prog_drum_set(3, 90)),
        ('Bang on an invisible drum kit!', prog_drum_set(3, 90)),
        ('Play the drums and finish with a big cymbal crash!', prog_drum_set(2, 95)),
    ], ('Perform an imaginary drum solo on an air drum kit.', prog_drum_set(3, 90))))

    specs.append(('air_guitar', [
        ('Play an imaginary electric guitar!', prog_air_guitar(4, 90)),
        ('Shred an air guitar solo!', prog_air_guitar(5, 95)),
        ('Strum an acoustic guitar.', prog_air_guitar(3, 70)),
        ('Pretend you are a rockstar playing guitar on stage.', prog_air_guitar(4, 90)),
    ], ('Play an energetic air guitar riff and return to standing.', prog_air_guitar(4, 90))))

    specs.append(('play_piano', [
        ('Play an imaginary grand piano.', prog_play_piano(2, 75)),
        ('Pretend you are Mozart playing a piano concerto.', prog_play_piano(2, 80)),
        ('Tickle the ivories on an invisible keyboard!', prog_play_piano(2, 75)),
        ('Mime playing a gentle melody on the piano.', prog_play_piano(1, 55)),
    ], ('Act like a concert pianist playing across the keys.', prog_play_piano(2, 75))))

    specs.append(('conduct_orchestra', [
        ('Conduct an orchestra!', prog_conduct_orchestra(3, 75)),
        ('Act like a symphony maestro conducting with a baton.', prog_conduct_orchestra(3, 75)),
        ('Lead a choir with dramatic conducting gestures.', prog_conduct_orchestra(2, 70)),
        ('Conduct three bars of music in triple time.', prog_conduct_orchestra(3, 80)),
    ], ('Pretend to conduct a grand symphony orchestra.', prog_conduct_orchestra(3, 75))))

    specs.append(('chef_stir_and_taste', [
        ('Act like a chef stirring a pot of soup and tasting it.', prog_stir_pot('right', 2, True, 70)),
        ('Stir a giant bubbling witch\'s cauldron!', prog_stir_pot('right', 3, False, 75)),
        ('Stir batter in a bowl with your left hand.', prog_stir_pot('left', 2, False, 70)),
        ('Mix a potion and take a taste test!', prog_stir_pot('left', 2, True, 70)),
    ], ('Pretend to stir a pot of sauce and taste a spoonful.', prog_stir_pot('right', 2, True, 70))))

    specs.append(('drink_from_cup', [
        ('Pretend to drink from a cup.', prog_drink_cup('right', 60)),
        ('Sip a warm mug of coffee with your right hand.', prog_drink_cup('right', 55)),
        ('Raise a glass for a toast and take a drink with your left hand.', prog_drink_cup('left', 60)),
        ('Chug an imaginary water bottle!', prog_drink_cup('right', 80)),
    ], ('Mime lifting a teacup to your mouth and taking a sip.', prog_drink_cup('right', 60))))

    specs.append(('wash_windows_mime', [
        ('Act like you are washing a window.', prog_wash_windows('one', 'right', 3, 75)),
        ('Wipe a mirror clean with both hands like a mime trapped behind glass.', prog_wash_windows('both', 'right', 3, 75)),
        ('Wax on, wax off! Polish with your left hand.', prog_wash_windows('one', 'left', 3, 75)),
        ('Scrub an imaginary windshield clean.', prog_wash_windows('both', 'right', 2, 80)),
    ], ('Mime wiping a large window with both front paws.', prog_wash_windows('both', 'right', 3, 75))))

    specs.append(('hammer_nail_mime', [
        ('Pretend to hammer a nail into wood.', prog_hammer_nail('right', 4, 85)),
        ('Use an imaginary hammer with your left hand.', prog_hammer_nail('left', 4, 85)),
        ('Pound three nails with a carpenter\'s hammer.', prog_hammer_nail('right', 3, 85)),
    ], ('Mime holding a nail and hammering it four times.', prog_hammer_nail('right', 4, 85))))

    specs.append(('lift_heavy_barbell', [
        ('Pretend to lift an impossibly heavy barbell!', prog_lift_barbell()),
        ('Act like an Olympic weightlifter doing a clean and jerk.', prog_lift_barbell()),
        ('Strain to press a giant boulder overhead in triumph!', prog_lift_barbell()),
        ('Show off your strength by lifting an imaginary heavyweight bar.', prog_lift_barbell()),
    ], ('Mime struggling to lift a heavy barbell overhead and celebrating.', prog_lift_barbell())))

    specs.append(('shadow_boxing', [
        ('Shadowbox!', prog_shadow_boxing(2, 90)),
        ('Act like a boxer throwing jabs, crosses, and dodging!', prog_shadow_boxing(2, 95)),
        ('Put up your dukes and throw a one-two punch combo!', prog_shadow_boxing(1, 90)),
        ('Warm up like Rocky Balboa shadowboxing in the ring.', prog_shadow_boxing(3, 95)),
    ], ('Throw two rounds of boxing combos with head movement.', prog_shadow_boxing(2, 90))))

    specs.append(('dj_turntable', [
        ('Act like a DJ scratching records and dropping the beat!', prog_dj_turntable(4, 90)),
        ('Hold one headphone to your ear and scratch on a turntable.', prog_dj_turntable(4, 90)),
        ('DJ spin that track!', prog_dj_turntable(3, 95)),
    ], ('Pretend you are a club DJ scratching vinyl and hyped for the drop.', prog_dj_turntable(4, 90))))

    specs.append(('row_boat_mime', [
        ('Pretend you are rowing a boat.', prog_row_boat(3, 70)),
        ('Row, row, row your boat gently down the stream!', prog_row_boat(3, 55)),
        ('Pull hard on both oars like an Olympic rower!', prog_row_boat(4, 85)),
    ], ('Mime rowing a rowboat with three smooth oar strokes.', prog_row_boat(3, 70))))

    specs.append(('cast_fishing_rod', [
        ('Pretend to cast a fishing rod and reel in a huge fish!', prog_cast_fishing(80)),
        ('Go fishing: cast your line, wait for a bite, and reel it in!', prog_cast_fishing(80)),
        ('Act like an angler hooking a big bass.', prog_cast_fishing(85)),
    ], ('Mime casting a fishing pole and reeling in a catch.', prog_cast_fishing(80))))

    specs.append(('dig_like_puppy', [
        ('Dig a hole like an excited puppy!', prog_dig_hole(4, 85)),
        ('Pretend to dig for buried treasure in the sand.', prog_dig_hole(4, 80)),
        ('Scrape and dig with your front paws.', prog_dig_hole(3, 80)),
    ], ('Act like a dog digging up a bone in the yard.', prog_dig_hole(4, 85))))

    specs.append(('bird_and_airplane', [
        ('Pretend you are an eagle flapping its wings!', prog_bird_airplane('bird', 3, 75)),
        ('Flap your arms like a bird trying to fly!', prog_bird_airplane('bird', 4, 85)),
        ('Act like an airplane banking left and right through the clouds.', prog_bird_airplane('airplane', 1, 70)),
        ('Spread your wings and soar like a glider plane.', prog_bird_airplane('airplane', 1, 60)),
    ], ('Imitate a bird flapping its wings three times.', prog_bird_airplane('bird', 3, 75))))

    specs.append(('cat_and_dog_impressions', [
        ('Act like a playful puppy doing a play-bow and wagging its tail!', prog_cat_dog_antics('play_bow', 3, 80)),
        ('Wag your tail happily!', prog_cat_dog_antics('play_bow', 4, 85)),
        ('Pretend you are a cat wiggling and pouncing on a mouse!', prog_cat_dog_antics('cat_pounce', 3, 85)),
        ('Stalk, wiggle your hips, and pounce like a kitten!', prog_cat_dog_antics('cat_pounce', 2, 85)),
    ], ('Impersonate a cat doing a pre-pounce wiggle and leaping forward.', prog_cat_dog_antics('cat_pounce', 3, 85))))

    specs.append(('crab_and_turtle_impressions', [
        ('Pretend you are a crab scuttling sideways and snapping its claws!', prog_crab_turtle('crab', 75)),
        ('Do a crab impression!', prog_crab_turtle('crab', 80)),
        ('Act like a shy turtle hiding in its shell and peeking back out.', prog_crab_turtle('turtle', 70)),
        ('Tuck into your turtle shell, wait, and cautiously poke your head out.', prog_crab_turtle('turtle', 65)),
    ], ('Imitate a turtle retreating into its shell and slowly peeking out.', prog_crab_turtle('turtle', 70))))

    specs.append(('romeo_and_superhero', [
        ('Play Romeo reaching up toward Juliet\'s balcony.', prog_dramatic_theater('romeo')),
        ('Reach longingly upward with your hand to your heart like a dramatic actor.', prog_dramatic_theater('romeo')),
        ('Do a superhero three-point landing pose!', prog_dramatic_theater('superhero')),
        ('Strike an epic superhero landing and rise up slowly.', prog_dramatic_theater('superhero')),
    ], ('Land in a dramatic superhero pose and slowly stand tall.', prog_dramatic_theater('superhero'))))

    specs.append(('faint_and_detective', [
        ('Faint dramatically and then wake back up!', prog_dramatic_theater('faint')),
        ('Swoon with your hand to your forehead and collapse, then pop back up!', prog_dramatic_theater('faint')),
        ('Act like Sherlock Holmes searching the floor for clues.', prog_dramatic_theater('detective')),
        ('Inspect the ground like a detective with a magnifying glass, then eureka!', prog_dramatic_theater('detective')),
    ], ('Act like a detective scanning the floor for clues and spotting one.', prog_dramatic_theater('detective'))))

    specs.append(('juggle_imaginary_balls', [
        ('Juggle three imaginary balls!', prog_juggle(3, 85)),
        ('Pretend you are a circus clown juggling!', prog_juggle(4, 90)),
        ('Mime juggling apples in the air with both hands.', prog_juggle(3, 80)),
        ('Toss and catch invisible juggling balls!', prog_juggle(3, 85)),
    ], ('Act like a juggler tossing balls back and forth in the air.', prog_juggle(3, 85))))

    specs.append(('wizard_magic_spell', [
        ('Cast a magic spell like a wizard!', prog_wizard_spell(70)),
        ('Abracadabra! Wave an imaginary magic wand and cast a spell!', prog_wizard_spell(75)),
        ('Pretend you are a sorcerer summoning arcane magic.', prog_wizard_spell(65)),
        ('Swirl your wand and shoot a magic beam forward!', prog_wizard_spell(80)),
    ], ('Mime a wizard gathering magic energy and casting a spell.', prog_wizard_spell(70))))

    specs.append(('zombie_thriller', [
        ('Act like a zombie!', prog_zombie_thriller(2, 75)),
        ('Do the Thriller zombie dance!', prog_zombie_thriller(3, 80)),
        ('Stretch your arms stiffly forward and lurch like a zombie.', prog_zombie_thriller(2, 70)),
        ('Pretend to be a spooky zombie walking at Halloween!', prog_zombie_thriller(2, 75)),
    ], ('Impersonate a zombie with stiff outstretched arms lurching side to side.', prog_zombie_thriller(2, 75))))

    specs.append(('t_rex_dinosaur', [
        ('Pretend you are a T-Rex!', prog_trex(80)),
        ('Act like a Tyrannosaurus Rex with tiny little arms!', prog_trex(85)),
        ('Tuck your front paws in like tiny dinosaur arms and roar!', prog_trex(80)),
        ('Do a fierce T-Rex dinosaur impression!', prog_trex(85)),
    ], ('Imitate a T-Rex dinosaur with short tucked front arms.', prog_trex(80))))

    specs.append(('karate_martial_arts', [
        ('Show me your karate moves!', prog_karate(90)),
        ('Bow, do the Karate Kid crane stance, and throw two karate chops!', prog_karate(90)),
        ('Act like a kung fu master practicing martial arts!', prog_karate(95)),
        ('Do a respectful dojo bow followed by sharp karate strikes.', prog_karate(85)),
    ], ('Perform a martial arts bow, wide crane stance, and twin karate chops.', prog_karate(90))))

    specs.append(('cowboy_lasso', [
        ('Twirl a cowboy lasso overhead and throw it!', prog_cowboy_lasso(4, 90)),
        ('Act like a rodeo cowboy roping a calf!', prog_cowboy_lasso(4, 95)),
        ('Yeehaw! Spin an imaginary lasso in the air and yank it back!', prog_cowboy_lasso(3, 90)),
        ('Pretend you are a cowboy swinging a lariat rope.', prog_cowboy_lasso(4, 85)),
    ], ('Mime a cowboy twirling a lasso overhead and casting it forward.', prog_cowboy_lasso(4, 90))))

    specs.append(('typing_fast_keyboard', [
        ('Type furiously on an imaginary computer keyboard!', prog_typing_keyboard(4, 95)),
        ('Act like a hacker typing code at lightning speed!', prog_typing_keyboard(5, 100)),
        ('Mime typing an angry email on a laptop.', prog_typing_keyboard(4, 95)),
        ('Pretend to type on an old-fashioned typewriter.', prog_typing_keyboard(3, 85)),
    ], ('Mime typing rapidly with both hands on an invisible keyboard.', prog_typing_keyboard(4, 95))))

    specs.append(('sneeze_achoo', [
        ('Pretend you are about to sneeze—achoo!', prog_sneeze()),
        ('Build up a giant sneeze: ah, ah, ACHOO!', prog_sneeze()),
        ('Act like pepper tickled your nose and let out a huge sneeze!', prog_sneeze()),
        ('Do a dramatic comic sneeze!', prog_sneeze()),
    ], ('Mime building up three inhales and sneezing explosively.', prog_sneeze())))

    specs.append(('mime_invisible_box', [
        ('Act like a French mime trapped inside an invisible box!', prog_mime_box(70)),
        ('Feel the walls and ceiling of an imaginary glass box.', prog_mime_box(65)),
        ('Do the classic mime stuck in a box routine!', prog_mime_box(70)),
        ('Press your paws against invisible walls all around you.', prog_mime_box(70)),
    ], ('Perform a mime routine feeling the front, sides, and top of an invisible box.', prog_mime_box(70))))

    specs.append(('opera_singer', [
        ('Sing dramatic opera!', prog_opera_singer(55)),
        ('Act like Pavarotti belting a grand opera high note and taking a bow!', prog_opera_singer(55)),
        ('Clasp your heart, fling your arms wide like an opera diva, and bow!', prog_opera_singer(55)),
        ('Perform a dramatic operatic aria without sound.', prog_opera_singer(50)),
    ], ('Mime an opera singer hitting a grand high note with wide arms and bowing.', prog_opera_singer(55))))

    # --- Pillar 5: Multi-Step Natural Compositions & Contextual Posture Starts ---
    specs.append(('multi_step_compositions', [
        ('First nod yes twice, pause for a second, then raise your right hand and finish standing.',
         [*prog_yes_no('yes', 2, 75)[:-1], hold(1.0), *prog_raise_hand('right', 'standing', 65)]),
        ('Look left, look right, then clap your hands three times.',
         [*prog_look('scan', 65)[:-1], *prog_clapping(3, 80)]),
        ('Give a polite bow, pause briefly, and salute with your right hand.',
         [face('bow'),
          op('body', translation_mm=[-5, 0, -2], rotation_deg=[0, 7, 0], legs=[], foot_offsets_mm=[], speed_pct=60, taper_deg=3),
          hold(0.7),
          op('body', translation_mm=[5, 0, 2], rotation_deg=[0, -7, 0], legs=[], foot_offsets_mm=[], speed_pct=60, taper_deg=3),
          hold(0.4),
          *prog_salute('right', 1, 75)]),
        ('Tap your left paw twice, tap your right paw twice, then jump up tall!',
         [*prog_tap_paw('front_left', 2, 80)[:-1],
          *prog_tap_paw('front_right', 2, 80)[1:-1],
          *prog_tiptoe_tall(75)]),
        ('Walk forward three steps, do a quick frog hop, and wave hello with your right hand.',
         [face('walk'), op('gait', command='walk', speed_pct=75, cycles=3), stand_pose(65),
          *prog_frog_impression(1, 85)[:-1],
          *prog_wave_hand('right', 2, 75, quick=True)]),
        ('Shake your head no twice, shrug it off with a laugh, and give a high five with your left paw.',
         [*prog_yes_no('no', 2, 75)[:-1], *prog_laugh_giggle(2, 85)[:-1], *prog_high_five('left', 80)]),
        ('Sneak low in a prowl, stand up tall in surprise, then do a superhero landing!',
         [*prog_sneak_prowl(35)[:-1], *prog_dramatic_theater('superhero')]),
        ('Stand up cleanly from your current posture.', [op('stand')]),
        ('Get back on your feet and stand normally.', [op('stand')]),
    ], ('First salute with your right hand, pause half a second, then nod yes twice.',
        [*prog_salute('right', 1, 75)[:-1], hold(0.5), *prog_yes_no('yes', 2, 75)])))

    # --- Pillar 6: Quadruped Leg & Hand Mastery (All 4 Legs + Standing/Seated Hands) ---
    specs.append(('lift_front_right_leg', [
        ('Lift the right front leg.', prog_lift_leg('front_right', 'normal', 1.0, 65)),
        ('Lift your front right leg.', prog_lift_leg('front_right', 'normal', 1.0, 65)),
        ('Please lift your right leg.', prog_lift_leg('front_right', 'normal', 1.0, 65)),
        ('Raise your right front leg and set it back down.', prog_lift_leg('front_right', 'normal', 1.0, 65)),
        ('Lift your right leg up and hold it for two seconds.', prog_lift_leg('front_right', 'normal', 2.0, 65)),
        ('Pick up your front right foot, pause briefly, and lower it.', prog_lift_leg('front_right', 'normal', 0.8, 65)),
        ('Slowly lift your right front leg and put it down gently.', prog_lift_leg('front_right', 'normal', 1.2, 35)),
        ('Hold your right front leg high in the air!', prog_lift_leg('front_right', 'high', 1.2, 75)),
    ], ('Lift your front right leg off the ground, hold briefly, and return to standing.',
        prog_lift_leg('front_right', 'normal', 1.0, 65))))

    specs.append(('lift_front_left_leg', [
        ('Lift the left front leg.', prog_lift_leg('front_left', 'normal', 1.0, 65)),
        ('Lift your front left leg.', prog_lift_leg('front_left', 'normal', 1.0, 65)),
        ('Please lift your left leg.', prog_lift_leg('front_left', 'normal', 1.0, 65)),
        ('Raise your left front leg and set it back down.', prog_lift_leg('front_left', 'normal', 1.0, 65)),
        ('Lift your left leg up and hold it for two seconds.', prog_lift_leg('front_left', 'normal', 2.0, 65)),
        ('Pick up your front left foot, pause briefly, and lower it.', prog_lift_leg('front_left', 'normal', 0.8, 65)),
        ('Slowly lift your left front leg and put it down gently.', prog_lift_leg('front_left', 'normal', 1.2, 35)),
        ('Hold your left front leg high in the air!', prog_lift_leg('front_left', 'high', 1.2, 75)),
    ], ('Lift your front left leg off the ground, hold briefly, and return to standing.',
        prog_lift_leg('front_left', 'normal', 1.0, 65))))

    specs.append(('lift_rear_right_leg', [
        ('Lift the right rear leg.', prog_lift_leg('rear_right', 'normal', 1.0, 65)),
        ('Lift your back right leg.', prog_lift_leg('rear_right', 'normal', 1.0, 65)),
        ('Lift your rear right leg for two seconds.', prog_lift_leg('rear_right', 'normal', 2.0, 65)),
        ('Raise your right hind leg and put it back down.', prog_lift_leg('rear_right', 'normal', 1.0, 65)),
        ('Pick up your back right foot, hold it up, and lower it.', prog_lift_leg('rear_right', 'normal', 1.0, 65)),
        ('Please lift the right back leg.', prog_lift_leg('rear_right', 'normal', 1.0, 65)),
        ('Slowly lift your rear right leg and set it down.', prog_lift_leg('rear_right', 'normal', 1.2, 35)),
        ('Hold your back right leg up high!', prog_lift_leg('rear_right', 'high', 1.2, 75)),
    ], ('Raise your back right leg off the floor, hold for a moment, and return to standing.',
        prog_lift_leg('rear_right', 'normal', 1.0, 65))))

    specs.append(('lift_rear_left_leg', [
        ('Lift the left rear leg.', prog_lift_leg('rear_left', 'normal', 1.0, 65)),
        ('Lift your back left leg.', prog_lift_leg('rear_left', 'normal', 1.0, 65)),
        ('Lift your rear left leg for two seconds.', prog_lift_leg('rear_left', 'normal', 2.0, 65)),
        ('Raise your left hind leg and put it back down.', prog_lift_leg('rear_left', 'normal', 1.0, 65)),
        ('Pick up your back left foot, hold it up, and lower it.', prog_lift_leg('rear_left', 'normal', 1.0, 65)),
        ('Please lift the left back leg.', prog_lift_leg('rear_left', 'normal', 1.0, 65)),
        ('Slowly lift your rear left leg and set it down.', prog_lift_leg('rear_left', 'normal', 1.2, 35)),
        ('Hold your back left leg up high!', prog_lift_leg('rear_left', 'high', 1.2, 75)),
    ], ('Raise your back left leg off the floor, hold for a moment, and return to standing.',
        prog_lift_leg('rear_left', 'normal', 1.0, 65))))

    specs.append(('standing_right_hand', [
        ('Lift your right hand.', prog_standing_hand('right', 'lift', 1.0, 65)),
        ('Please lift your right hand.', prog_standing_hand('right', 'lift', 1.0, 65)),
        ('Lift the right hand.', prog_standing_hand('right', 'lift', 1.0, 65)),
        ('Hold up your right hand for two seconds.', prog_standing_hand('right', 'lift', 2.0, 65)),
        ('Reach forward with your right hand.', prog_standing_hand('right', 'reach', 1.0, 65)),
        ('Hold out your right hand.', prog_standing_hand('right', 'reach', 1.0, 65)),
        ('Wiggle your right hand in the air!', prog_standing_hand('right', 'wiggle', 1.0, 75)),
    ], ('While standing, lift your right hand up, pause, and set it back down.',
        prog_standing_hand('right', 'lift', 1.0, 65))))

    specs.append(('standing_left_hand', [
        ('Lift your left hand.', prog_standing_hand('left', 'lift', 1.0, 65)),
        ('Please lift your left hand.', prog_standing_hand('left', 'lift', 1.0, 65)),
        ('Lift the left hand.', prog_standing_hand('left', 'lift', 1.0, 65)),
        ('Hold up your left hand for two seconds.', prog_standing_hand('left', 'lift', 2.0, 65)),
        ('Reach forward with your left hand.', prog_standing_hand('left', 'reach', 1.0, 65)),
        ('Hold out your left hand.', prog_standing_hand('left', 'reach', 1.0, 65)),
        ('Wiggle your left hand in the air!', prog_standing_hand('left', 'wiggle', 1.0, 75)),
    ], ('While standing, lift your left hand up, pause, and set it back down.',
        prog_standing_hand('left', 'lift', 1.0, 65))))

    specs.append(('both_hands_reach_and_jazz', [
        ('Lift both hands.', prog_raise_hand('both', 'seated', 70, 0.9)),
        ('Please lift both of your hands.', prog_raise_hand('both', 'seated', 70, 1.0)),
        ('Reach forward with both hands.', prog_both_hands_gesture('reach', 3, 65)),
        ('Hold out both hands in front of you.', prog_both_hands_gesture('reach', 3, 65)),
        ('Spread both hands wide apart.', prog_both_hands_gesture('wide', 3, 70)),
        ('Jazz hands! Wiggle both hands in the air!', prog_both_hands_gesture('jazz', 3, 75)),
    ], ('Sit back, reach both hands forward, pause, and return to standing.',
        prog_both_hands_gesture('reach', 3, 65))))

    specs.append(('leg_stretch_and_shake', [
        ('Stretch your right front leg forward.', prog_leg_stretch_shake('front_right', 'stretch', 60)),
        ('Stretch your left front leg forward.', prog_leg_stretch_shake('front_left', 'stretch', 60)),
        ('Stretch your back right leg straight back.', prog_leg_stretch_shake('rear_right', 'stretch', 60)),
        ('Stretch your back left leg straight back.', prog_leg_stretch_shake('rear_left', 'stretch', 60)),
        ('Shake your right front leg!', prog_leg_stretch_shake('front_right', 'shake', 70)),
        ('Shake your left front leg!', prog_leg_stretch_shake('front_left', 'shake', 70)),
        ('Shake out your back right leg.', prog_leg_stretch_shake('rear_right', 'shake', 70)),
        ('Shake out your back left leg.', prog_leg_stretch_shake('rear_left', 'shake', 70)),
    ], ('Extend your right rear leg backward in a stretch, hold briefly, and return to stand.',
        prog_leg_stretch_shake('rear_right', 'stretch', 60))))

    specs.append(('alternate_legs_and_hands', [
        ('Lift your right front leg, then lift your left front leg.',
         prog_alternate_limbs(('front_right', 'front_left'), 0.45, 70)),
        ('Put your feet in the air right foot first then put it down then left foot.',
         prog_alternate_limbs(('front_right', 'front_left'), 0.45, 70)),
        ('Lift your left front leg, then lift your right front leg.',
         prog_alternate_limbs(('front_left', 'front_right'), 0.45, 70)),
        ('Put your feet in the air left foot first then put it down then right foot.',
         prog_alternate_limbs(('front_left', 'front_right'), 0.45, 70)),
        ('Lift your right hand, then lift your left hand.',
         prog_alternate_limbs(('front_right', 'front_left'), 0.45, 70)),
        ('Lift your left hand, then lift your right hand.',
         prog_alternate_limbs(('front_left', 'front_right'), 0.45, 70)),
        ('Alternate lifting your back left leg and back right leg.',
         prog_alternate_limbs(('rear_left', 'rear_right'), 0.45, 70)),
        ('March in place by lifting each of your four legs one at a time.',
         prog_alternate_limbs(('front_left', 'rear_right', 'front_right', 'rear_left'), 0.35, 75)),
    ], ('Lift your front left leg, set it down, then lift your front right leg and finish standing.',
        prog_alternate_limbs(('front_left', 'front_right'), 0.45, 70))))

    # --- Pillar 7: Stateful Postures, Origin-Preserving Gestures & Narrative Arcs ---
    specs.append(('posture_stand_hold', [
        ('stand', prog_posture_hold('stand')),
        ('Stand up.', prog_posture_hold('stand')),
        ('Please stand.', prog_posture_hold('stand')),
        ('Stand up straight.', prog_posture_hold('stand')),
        ('Get back up onto your feet.', prog_posture_hold('stand')),
        ('Return to standing.', prog_posture_hold('stand')),
    ], ('Rise back up into your neutral standing posture.', prog_posture_hold('stand'))))

    specs.append(('polite_bow', [
        ('bow', prog_polite_bow(55, 1.0)),
        ('Take a bow.', prog_polite_bow(55, 1.0)),
        ('Please bow.', prog_polite_bow(55, 1.0)),
        ('Give a deep polite bow.', prog_polite_bow(50, 1.2)),
        ('Bow respectfully to the audience.', prog_polite_bow(55, 1.0)),
        ('Take a quick curtain-call bow!', prog_polite_bow(70, 0.7)),
    ], ('Bow politely and return to your starting posture.', prog_polite_bow(55, 1.0))))

    specs.append(('posture_sit_hold', [
        ('sit', prog_posture_hold('sit', 55, 0.8)),
        ('Sit down.', prog_posture_hold('sit', 55, 0.8)),
        ('Please sit.', prog_posture_hold('sit', 55, 0.8)),
        ('Take a seat and stay sitting.', prog_posture_hold('sit', 55, 1.0)),
        ('Sit nicely and hold that pose.', prog_posture_hold('sit', 55, 1.0)),
        ('Go into a seated posture.', prog_posture_hold('sit', 55, 0.8)),
        ('Sit!', prog_posture_hold('sit', 65, 0.8)),
    ], ('Have a seat and stay seated.', prog_posture_hold('sit', 55, 0.8))))

    specs.append(('posture_lay_down_hold', [
        ('lie down', prog_posture_hold('lay_down', 55, 0.9)),
        ('Lie down.', prog_posture_hold('lay_down', 55, 0.9)),
        ('Please lie down.', prog_posture_hold('lay_down', 55, 0.9)),
        ('Lay down flat on the floor.', prog_posture_hold('lay_down', 55, 1.0)),
        ('Go lie down and stay down.', prog_posture_hold('lay_down', 50, 1.0)),
        ('Get down on your belly and rest there.', prog_posture_hold('lay_down', 50, 1.0)),
        ('Lie flat on the ground.', prog_posture_hold('lay_down', 55, 0.9)),
    ], ('Lower yourself flat onto the floor and stay lying down.', prog_posture_hold('lay_down', 55, 0.9))))

    specs.append(('posture_play_dead_hold', [
        ('play dead', prog_posture_hold('dead', 70, 1.0)),
        ('Play dead!', prog_posture_hold('dead', 70, 1.0)),
        ('Bang! You are dead!', prog_posture_hold('dead', 75, 1.0)),
        ('Pretend to be dead and stay down.', prog_posture_hold('dead', 70, 1.2)),
        ('Drop dead right now!', prog_posture_hold('dead', 80, 1.0)),
        ('Do your play-dead act and hold still.', prog_posture_hold('dead', 70, 1.2)),
        ('Act dead on the floor.', prog_posture_hold('dead', 65, 1.0)),
    ], ('Dramatically play dead and remain still on the ground.', prog_posture_hold('dead', 70, 1.0))))

    specs.append(('posture_crouch_rest_hold', [
        ('crouch', prog_posture_hold('crouch', 55, 0.9)),
        ('rest', prog_posture_hold('rest', 50, 1.0)),
        ('Crouch down low and stay there.', prog_posture_hold('crouch', 55, 0.9)),
        ('Get into a low crouch and hold it.', prog_posture_hold('crouch', 55, 0.9)),
        ('Stay low in a crouch.', prog_posture_hold('crouch', 50, 0.9)),
        ('Settle into your resting pose and stay.', prog_posture_hold('rest', 50, 1.0)),
        ('Tuck into a quiet rest posture.', prog_posture_hold('rest', 50, 1.0)),
    ], ('Drop into a low crouch and hold the position.', prog_posture_hold('crouch', 55, 0.9))))

    specs.append(('seated_gesture_chains', [
        ('Sit, then wave, then return to sit.', prog_seated_gesture_chain('wave', 'right', 'sit', 75)),
        ('Sit down, wave hello with your right hand, and stay sitting.', prog_seated_gesture_chain('wave', 'right', 'sit', 75)),
        ('Take a seat, wave with your left paw, and stay seated.', prog_seated_gesture_chain('wave', 'left', 'sit', 75)),
        ('Sit down, point forward, then return to sitting.', prog_seated_gesture_chain('point', 'right', 'sit', 70)),
        ('Sit, clap three times happily, and stay in your sit.', prog_seated_gesture_chain('clap', 'right', 'sit', 80)),
        ('Sit down, give a salute, and then lie down flat.', prog_seated_gesture_chain('salute', 'right', 'lay_down', 70)),
        ('Sit down, wave hello, and then stand back up.', prog_seated_gesture_chain('wave', 'right', 'stand', 75)),
    ], ('Sit down, wave your left hand, and return to sitting.', prog_seated_gesture_chain('wave', 'left', 'sit', 75))))

    specs.append(('party_and_collapse_arcs', [
        ('Party till you fall down dead!', prog_party_collapse('dead', 'party', 85)),
        ('Party until you fall down dead.', prog_party_collapse('dead', 'party', 85)),
        ('Dance like crazy until you collapse and play dead!', prog_party_collapse('dead', 'party', 90)),
        ('Celebrate wildly, get dizzy, and flop down dead!', prog_party_collapse('dead', 'party', 85)),
        ('Boogie hard till you drop dead on the floor!', prog_party_collapse('dead', 'party', 90)),
        ('Rock out and headbang until you pass out dead!', prog_party_collapse('dead', 'headbang', 90)),
        ('Dance until you are completely exhausted and lie down flat.', prog_party_collapse('lay_down', 'party', 80)),
        ('Party hard until you tire yourself out and go lie down.', prog_party_collapse('lay_down', 'party', 80)),
    ], ('Dance and party wildly until you get dizzy and fall over dead!', prog_party_collapse('dead', 'party', 85))))

    specs.append(('recovery_and_revival_arcs', [
        ('Play dead for a moment, then suddenly pop back up and celebrate!', prog_dead_revive('celebrate')),
        ('Pretend to die, pause, then spring back to life and wave!', prog_dead_revive('wave')),
        ('Play dead, then wake up and do a big stretch!', prog_dead_revive('stretch')),
        ('Act dead on the floor, then jump back up happily!', prog_dead_revive('celebrate')),
    ], ('Play dead briefly, then pop back up onto your feet and wave hello!', prog_dead_revive('wave'))))

    specs.append(('posture_transition_chains', [
        ('Take a bow and then sit down.', prog_posture_transition_chain('bow', 'sit')),
        ('Bow politely, then lie down flat.', prog_posture_transition_chain('bow', 'lay_down')),
        ('Do a stretch and then lie back down to rest.', prog_posture_transition_chain('stretch', 'lay_down')),
        ('Wave goodbye and then lie down to sleep.', prog_posture_transition_chain('wave', 'lay_down')),
        ('Do a little salsa dance and finish sitting down.', prog_posture_transition_chain('dance', 'sit')),
        ('Stretch your arms out and then take a seat.', prog_posture_transition_chain('stretch', 'sit')),
    ], ('Give a polite bow and then settle into a seated posture.', prog_posture_transition_chain('bow', 'sit'))))

    specs.append(('vehicle_cornering_and_banking', [
        ('Please pretend that you are on a motorcycle riding through the mountain passes, leaning into the curves!', prog_cornering_ride('motorcycle', 3, 75)),
        ('Act like a motorcycle racer banking left and right through winding canyon turns!', prog_cornering_ride('motorcycle', 4, 85)),
        ('Pretend to ride a sportbike carving slowly and smoothly through mountain switchbacks.', prog_cornering_ride('motorcycle', 2, 45)),
        ('Carve left and right like a skier weaving down a slalom course!', prog_cornering_ride('slalom', 3, 80)),
        ('Pretend you are surfing a big wave and carving back and forth!', prog_cornering_ride('slalom', 3, 75)),
        ('Lean into the turns like a racecar zooming through chicanes!', prog_cornering_ride('motorcycle', 3, 90)),
    ], ('Mime riding a motorcycle leaning left and right through mountain turns, then return to level stand.',
        prog_cornering_ride('motorcycle', 2, 75))))

    def casual_prompt(text: str) -> str:
        cleaned = text.strip().rstrip('.!?').replace('—', ' ').replace('-', ' ')
        return ' '.join(cleaned.lower().split())

    train_rows = []
    eval_rows = []
    seen_queries = set()
    seen_ids = set(discarded_ids)
    program_bucket_counts: dict[tuple[str, str, str], int] = {}

    obs_cycle = ('stand', 'splayed_stand', 'sit', 'crouch', 'rest', 'lay_down', 'splayed_stand')
    nonstand_cycle = ('splayed_stand', 'sit', 'crouch', 'rest', 'lay_down')
    origin_sensitive_fams = {
        'raise_right_hand', 'raise_left_hand', 'raise_both_hands',
        'wave_right_hand', 'wave_left_hand', 'wave_both_hands',
        'point_right', 'point_left', 'salute_right_hand', 'salute_left_hand',
        'clapping_applause', 'shake_hands', 'high_five', 'fist_bump', 'beckon_come_here',
        'polite_bow', 'full_body_stretch', 'pushups_and_squats', 'yes_and_no_gestures', 'laugh_and_sigh',
        'head_tilt_curious', 'look_directions', 'vehicle_cornering_and_banking',
        'moonwalk_dance', 'salsa_dance', 'macarena_dance', 'disco_dance',
        'lift_front_right_leg', 'lift_front_left_leg', 'lift_rear_right_leg', 'lift_rear_left_leg',
        'standing_right_hand', 'standing_left_hand', 'both_hands_reach_and_jazz',
        'leg_stretch_and_shake', 'alternate_legs_and_hands',
    }
    multi_origin_stateful_fams = {
        'posture_stand_hold', 'posture_sit_hold', 'posture_lay_down_hold', 'posture_play_dead_hold',
        'posture_crouch_rest_hold', 'seated_gesture_chains', 'party_and_collapse_arcs',
        'recovery_and_revival_arcs', 'posture_transition_chains',
    }
    all_posture_starts = ('stand', 'splayed_stand', 'sit', 'crouch', 'rest', 'lay_down', 'dead')

    for fam_idx, (fam, train_items, eval_item) in enumerate(specs):
        for item_idx, (prompt, program) in enumerate(train_items):
            low = prompt.lower()
            if fam in multi_origin_stateful_fams:
                modes = [
                    'stand',
                    all_posture_starts[(fam_idx + item_idx) % len(all_posture_starts)],
                    all_posture_starts[(fam_idx + item_idx + 2) % len(all_posture_starts)],
                ]
                if item_idx == 0:
                    modes.insert(0, None)
            elif fam in origin_sensitive_fams:
                modes = ['stand', 'sit', nonstand_cycle[(fam_idx + item_idx) % len(nonstand_cycle)]]
                if item_idx == 0:
                    modes.insert(0, None)
            elif item_idx == 0 or 'left' in low or 'right' in low or 'wave' in low or 'paw' in low:
                modes = [None, 'stand', 'sit' if item_idx % 2 == 0 else nonstand_cycle[(fam_idx + item_idx) % len(nonstand_cycle)]]
            elif item_idx in (1, 2):
                modes = ['stand', obs_cycle[(fam_idx + item_idx) % len(obs_cycle)]]
            else:
                modes = [None if (fam_idx + item_idx) % 4 == 0 else obs_cycle[(fam_idx + item_idx) % len(obs_cycle)]]
            req_variants = []
            for m_idx, mode in enumerate(modes):
                use_casual = item_idx >= 2 and (fam_idx + item_idx + m_idx) % 2 == 1
                req_text = casual_prompt(prompt) if use_casual else prompt
                seed_val = 1 + fam_idx * 17 + item_idx * 3 + m_idx
                req_variants.append((req_text, mode, seed_val))
            if item_idx == 0:
                req_variants.append((casual_prompt(prompt), 'splayed_stand', 2001 + fam_idx * 13 + item_idx))
                req_variants.append((casual_prompt(prompt), 'sit', 3001 + fam_idx * 11 + item_idx))
                if 'left' in fam or 'right' in fam:
                    req_variants.append((casual_prompt(prompt), None, 0))
            for req_text, mode, seed_val in req_variants:
                row = make_entry(
                    req_text, program, fam, with_observation=mode, seed=seed_val,
                    split='train', wire_format=wire_format,
                )
                if row['query'] in seen_queries or row['id'] in seen_ids:
                    continue
                bucket_key = (fam, str(mode), compact(row['answers']))
                max_dup = 2 if mode is None else 3
                if program_bucket_counts.get(bucket_key, 0) >= max_dup:
                    continue
                program_bucket_counts[bucket_key] = program_bucket_counts.get(bucket_key, 0) + 1
                seen_queries.add(row['query'])
                seen_ids.add(row['id'])
                train_rows.append(row)

        eval_prompt, eval_prog = eval_item
        eval_req = casual_prompt(eval_prompt) if fam_idx % 3 == 1 else eval_prompt
        eval_mode = (
            'sit' if (fam in origin_sensitive_fams and fam_idx % 2 == 0)
            else ('stand' if fam_idx % 2 else 'sit')
        )
        if fam == 'stop_and_faces':
            eval_mode = 'stand'
        erow = make_entry(
            eval_req, eval_prog, fam, with_observation=eval_mode, seed=901 + fam_idx,
            split='evaluation', wire_format=wire_format,
        )
        if erow['query'] not in seen_queries and erow['id'] not in seen_ids:
            seen_queries.add(erow['query'])
            seen_ids.add(erow['id'])
            eval_rows.append(erow)

    return train_rows, eval_rows


def rebuild_training_dataset(dataset_dir: Path, *, wire_format: str = COMPACT_FORMAT) -> dict:
    """Rebuild training-data/ cleanly: drop walk_locomotion & superseded natural_legacy_* duplicates,
    preserve the 9 unique legacy gestures, and project all queries onto wire_format.
    """
    dataset_dir = Path(dataset_dir)
    manifest_path = dataset_dir / 'manifest.json'
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    existing_train = [
        json.loads(line) for line in (dataset_dir / 'train.jsonl').read_text().splitlines() if line.strip()
    ]
    existing_eval = [
        json.loads(line) for line in (dataset_dir / 'evaluation.jsonl').read_text().splitlines() if line.strip()
    ]

    discarded_by_id: dict[str, dict] = {
        item['id']: item for item in manifest.get('discarded_examples', []) if isinstance(item, dict) and item.get('id')
    }
    retained_legacy: list[dict] = []
    removed_walk = 0
    removed_legacy_dup = 0

    for row in existing_train:
        fam = row.get('family', '')
        ref = row.get('reference_motion')
        if fam == 'freestyle_walk_locomotion':
            removed_walk += 1
            discarded_by_id.setdefault(row['id'], {
                'id': row['id'],
                'replacement_id': None,
                'reason': 'walk_locomotion retired from Freestyle: Microduck move_body owns locomotion',
            })
            continue
        if fam == 'recorded_input_stand' or (ref is not None and ref in SUPERSEDED_LEGACY_MOTIONS):
            removed_legacy_dup += 1
            discarded_by_id.setdefault(row['id'], {
                'id': row['id'],
                'replacement_id': None,
                'reason': f'superseded legacy duplicate ({fam}) replaced by origin-aware freestyle_* curriculum',
            })
            continue
        if ref is not None and ref in UNIQUE_LEGACY_MOTIONS:
            clean_row = copy.deepcopy(row)
            q_obj = json.loads(clean_row['query'])
            projected = model_query(enrich(q_obj), ENCODING, wire_format=wire_format)
            clean_row['query'] = compact(projected)
            retained_legacy.append(clean_row)

    for row in existing_eval:
        fam = row.get('family', '')
        ref = row.get('reference_motion')
        if fam == 'freestyle_walk_locomotion':
            removed_walk += 1
            discarded_by_id.setdefault(row['id'], {
                'id': row['id'],
                'replacement_id': None,
                'reason': 'walk_locomotion retired from Freestyle: Microduck move_body owns locomotion',
            })
        elif ref is not None and ref in SUPERSEDED_LEGACY_MOTIONS:
            removed_legacy_dup += 1
            discarded_by_id.setdefault(row['id'], {
                'id': row['id'],
                'replacement_id': None,
                'reason': f'superseded legacy eval duplicate ({fam}) replaced by freestyle_* curriculum',
            })

    discarded_ids = set(discarded_by_id)
    new_train, new_eval = build_curriculum_splits(discarded_ids=discarded_ids, wire_format=wire_format)

    seen_queries = {r['query'] for r in new_train} | {r['query'] for r in new_eval}
    seen_ids = {r['id'] for r in new_train} | {r['id'] for r in new_eval}
    merged_train = []
    for row in retained_legacy:
        if row['id'] not in seen_ids and row['query'] not in seen_queries:
            seen_ids.add(row['id'])
            seen_queries.add(row['query'])
            merged_train.append(row)
    merged_train.extend(new_train)
    merged_train.sort(key=lambda r: r['id'])
    new_eval.sort(key=lambda r: r['id'])

    # Validate every single emitted row against ProgramEncoding schema.
    for row in (*merged_train, *new_eval):
        VALIDATOR.validate(row['answers'])

    wire_doc = {'format': wire_format, 'joint_order': list(JOINTS)}
    (dataset_dir / 'wire.json').write_text(compact(wire_doc) + '\n')
    (dataset_dir / 'train.jsonl').write_text(''.join(compact(r) + '\n' for r in merged_train))
    (dataset_dir / 'evaluation.jsonl').write_text(''.join(compact(r) + '\n' for r in new_eval))
    (dataset_dir / 'tools.json').write_text(compact(CONTRACT) + '\n')
    if not (dataset_dir / 'system.txt').exists():
        (dataset_dir / 'system.txt').write_text('')
    if not (dataset_dir / 'regression-evaluation.jsonl').exists():
        (dataset_dir / 'regression-evaluation.jsonl').write_text('')

    tracked_files = (
        'system.txt', 'tools.json', 'wire.json', 'train.jsonl',
        'evaluation.jsonl', 'regression-evaluation.jsonl', 'reference-checks.json',
    )
    file_hashes = {
        name: hashlib.sha256((dataset_dir / name).read_bytes()).hexdigest()
        for name in tracked_files
        if (dataset_dir / name).exists()
    }
    new_manifest = {
        'version': wire_format,
        'source': 'V2 twelve-servo compositional Freestyle curriculum + unique non-duplicated legacy gestures',
        'training_rows': len(merged_train),
        'ordinary_rows': len(merged_train),
        'evaluation_rows': len(new_eval),
        'training_launched': False,
        'splits': {
            'train': len(merged_train),
            'evaluation': len(new_eval),
            'regression-evaluation': 0,
        },
        'encoding_sha256': hashlib.sha256(Path(__file__).with_name('compact_wire.py').read_bytes()).hexdigest(),
        'discarded_examples': sorted(discarded_by_id.values(), key=lambda x: x['id']),
        'files': file_hashes,
    }
    manifest_path.write_text(json.dumps(new_manifest, indent=2) + '\n')
    return {
        'wire_format': wire_format,
        'train_rows': len(merged_train),
        'eval_rows': len(new_eval),
        'retained_unique_legacy_rows': len(retained_legacy),
        'removed_walk_rows': removed_walk,
        'removed_superseded_legacy_rows': removed_legacy_dup,
    }


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Rebuild the Freestyle training dataset cleanly.')
    parser.add_argument('--rebuild-dataset', type=Path, default=Path(__file__).with_name('training-data'))
    parser.add_argument('--wire-format', default=COMPACT_FORMAT)
    args = parser.parse_args()
    print(json.dumps(rebuild_training_dataset(args.rebuild_dataset, wire_format=args.wire_format), indent=2))
