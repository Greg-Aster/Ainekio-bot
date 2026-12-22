from __future__ import annotations

import math
import time
from collections import deque
from copy import deepcopy
from uuid import uuid4

DEFAULTS = {
    "wake_enabled": True, "tip_enabled": True, "rapid_enabled": True,
    "tip_degrees": 60.0, "tip_clear_degrees": 45.0, "tip_hold_ms": 300,
    "rapid_accel_g": 0.75, "rapid_clear_accel_g": 0.35,
    "rapid_rotation_dps": 180.0, "rapid_clear_rotation_dps": 90.0,
    "motion_cooldown_s": 10.0,
}

RELEASE_SETTLE_US = 1_200_000
HOLD_SETTLE_US = 600_000
GROSS_WRENCH_ACCEL_G = 4.0
GROSS_WRENCH_ROTATION_DPS = 420.0
UNCOMMANDED_YAW_WRENCH_DEGREES = 60.0
UNCOMMANDED_YAW_MIN_ROTATION_DPS = 25.0
STATIONARY_YAW_REANCHOR_DPS = 5.0


def _is_turning_commanded(motion, body_command, body_command_sequence=None):
    if isinstance(motion, dict):
        if motion.get("activity") in {"clip", "freestyle", "manual"}:
            return True
        if motion.get("command") in {"turn", "turn_left", "turn_right"}:
            return True
    if isinstance(body_command, dict):
        motion_seq = motion.get("sequence") if isinstance(motion, dict) else None
        cmd_seq = body_command.get("update", body_command.get("seq"))
        seq_matches = (
            motion_seq is None
            or (body_command_sequence is None and cmd_seq is None)
            or motion_seq in {body_command_sequence, cmd_seq, body_command.get("seq")}
        )
        if seq_matches:
            if body_command.get("dir") in {"left", "right"}:
                return True
            turn_val = body_command.get("turn")
            if isinstance(turn_val, (int, float)) and not isinstance(turn_val, bool) and abs(turn_val) > 0:
                return True
            twist = body_command.get("twist")
            if isinstance(twist, dict):
                wz = twist.get("wz", twist.get("yaw", 0))
                if isinstance(wz, (int, float)) and not isinstance(wz, bool) and abs(wz) > 1e-3:
                    return True
    return False


def validate_settings(value):
    # Preserve the owner's existing interval when upgrading rapid-only settings.
    if isinstance(value, dict):
        value = dict(value)
        previous = value.pop("rapid_cooldown_s", DEFAULTS["motion_cooldown_s"])
        value.setdefault("motion_cooldown_s", previous)
    if not isinstance(value, dict) or set(value) != set(DEFAULTS):
        raise ValueError("Body event settings must contain all event controls")
    for key, default in DEFAULTS.items():
        item = value[key]
        if isinstance(default, bool):
            if type(item) is not bool:
                raise ValueError(f"{key} must be boolean")
        elif type(item) not in (int, float) or not math.isfinite(item) or item < 0:
            raise ValueError(f"{key} must be a finite non-negative number")
    if not 0 <= value["tip_clear_degrees"] < value["tip_degrees"] <= 180:
        raise ValueError("Tilt clear threshold must be below the trigger threshold (up to 180 degrees)")
    for trigger, clear in (("rapid_accel_g", "rapid_clear_accel_g"),
                           ("rapid_rotation_dps", "rapid_clear_rotation_dps")):
        if value[clear] >= value[trigger]:
            raise ValueError(f"{clear} must be below {trigger}")
    return dict(value)


class BodyEvents:
    """Measurements to events; behavior belongs to the consuming model owners."""
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.last_motion_report = {}
        self.settings = {}
        self.states = {}
        self.feedback_states = {}
        self.recent = deque(maxlen=30)

    def configure(self, robot_id, value):
        self.settings[robot_id] = validate_settings(value)
        self.states.pop(robot_id, None)

    def config(self, robot_id):
        return dict(self.settings.get(robot_id, DEFAULTS))

    def observation(self, robot_id, epoch, imu):
        """Read the existing detector state without inventing unavailable sensors."""
        state = self.states.get(robot_id, {})
        known = (self.config(robot_id)['tip_enabled'] and imu.get('available')
                 and imu.get('fresh') and state.get('identity') == (epoch,imu.get('boot_id')))
        return {'tipped':bool(state.get('tipped')) if known else None,
                'slip':None}  # No host/hardware slip detector is implemented.

    def event(self, robot_id, epoch, kind, data, event_id=None):
        event = {"t": "event", "name": "body_event", "robot_id": robot_id,
                 "epoch": epoch, "event_id": event_id or uuid4().hex,
                 "data": {"kind": kind, **deepcopy(data)}}
        self.recent.append(deepcopy(event))
        return event

    def servo_stall(self, robot_id, epoch, message):
        legs = ("rear_left", "rear_right", "front_left", "front_right")
        roles = ("shoulder", "carrier", "crank")
        joints = [{"id": j, "name": f"{legs[j // 3]}_{roles[j % 3]}"}
                  for j in range(12) if message["joint_mask"] & (1 << j)]
        return self.event(robot_id, epoch, "servo_stall", {
            "joints": joints, "joint_mask": message["joint_mask"],
            "command_sequence": message["seq"], "clock_us": message["clock_us"],
            "outputs_released": message["outputs_released"],
            "reason": "no_position_progress",
        }, message["event_id"])

    def observe_feedback(self, robot_id, epoch, health, *, output_armed=True):
        state = self.feedback_states.setdefault(robot_id, {})
        if state.get("epoch") != epoch:
            state.clear()
            state.update(epoch=epoch, reported=None)
        if not health["enabled"]:
            state.clear()
            return []
        # Acquisition can fail without advancing its scan. Episode state below
        # suppresses repeats without hiding a newly unavailable reader.
        # Unpowered servos rest under gravity outside powered stand-range bounds;
        # only hardware reader faults apply while outputs are unarmed.
        reasons = ("unavailable", "clipped", "below_calibration", "above_calibration")
        active_reasons = reasons if output_armed else ("unavailable", "clipped")
        signature = tuple(
            health[reason + "_mask"] if reason in active_reasons else 0
            for reason in reasons
        )
        if (
            not output_armed
            and signature == (0, 0, 0, 0)
            and state["reported"] is not None
            and state["reported"][:2] == (0, 0)
        ):
            state["reported"] = None
            return []
        mask = 0
        for value in signature:
            mask |= value
        fault = bool(mask)
        if signature == state["reported"] or (not fault and state["reported"] is None):
            return []
        # Feedback health is execution evidence. A reaction face or a recent
        # motion notification must not hide it from the motion recovery owner.
        # Report changed affected joints/reasons, not repeated sensor samples.
        state["reported"] = signature
        legs = ("rear_left", "rear_right", "front_left", "front_right")
        roles = ("shoulder", "carrier", "crank")
        return [self.event(robot_id, epoch,
            "servo_feedback_fault" if fault else "servo_feedback_restored", {
                "joint_mask": mask,
                "joints": [{"id": j, "name": f"{legs[j // 3]}_{roles[j % 3]}",
                            "signal_millivolts": health["signal_millivolts"][j],
                            "reasons": [reason for reason in active_reasons if health[reason + "_mask"] & (1 << j)]}
                           for j in range(12) if mask & (1 << j)],
                "feedback": health,
                "outputs_released": False,
                "motion_policy": "continue_authored_motion",
                "supply_voltage_available": False,
            })]

    def wake(self, robot_id, epoch, reason, event_id=None, clock_us=None):
        if not self.config(robot_id)["wake_enabled"]:
            return None
        return self.event(robot_id, epoch, "wake", {"reason": reason,
            "clock_us": clock_us}, event_id)

    def observe(self, robot_id, epoch, imu, *, body_command=None, body_command_sequence=None):
        config = self.config(robot_id)
        identity = (epoch, imu.get("boot_id"))
        state = self.states.setdefault(robot_id, {})
        if state.get("identity") != identity:
            state.clear()
            state.update(identity=identity, tipped=False, rapid=False)
        # Sensor flags describe measurement availability, not permission to move.
        if not imu.get("available") or not imu.get("fresh"):
            state.pop("tip_since", None)
            return []
        at = imu["timestamp_us"]
        if at <= state.get("last_sample", -1):
            return []
        state["last_sample"] = at
        motion = imu.get("motion")
        if motion is None:
            state.pop("motion", None)
        elif max(motion["started_us"], motion["sampled_us"]) <= at:
            state["motion"] = motion
        else:
            # A just-written target cannot explain an older sensor sample.
            motion = state.get("motion")
        phase = motion.get("phase") if isinstance(motion, dict) else None
        motion_seq = motion.get("sequence") if isinstance(motion, dict) else None
        prev_phase = state.get("last_phase")
        prev_motion_seq = state.get("last_motion_seq")
        sampled_us = motion.get("sampled_us") if isinstance(motion, dict) else None
        has_valid_sampled_us = isinstance(sampled_us, int) and not isinstance(sampled_us, bool) and sampled_us > 0
        if phase == "off":
            if prev_phase not in (None, "off"):
                state["release_settle_until_us"] = max(at, sampled_us if has_valid_sampled_us else at) + RELEASE_SETTLE_US
        elif phase is not None:
            state.pop("release_settle_until_us", None)
        if phase == "hold":
            if prev_phase in {"entry", "motion", "replanning"}:
                state["hold_settle_until_us"] = max(at, sampled_us if has_valid_sampled_us else at) + HOLD_SETTLE_US
        else:
            state.pop("hold_settle_until_us", None)
        state["last_phase"] = phase
        state["last_motion_seq"] = motion_seq
        w, x, y, z = imu["orientation_wxyz"]
        actual_up = [2*(x*z-w*y), 2*(y*z+w*x), 1-2*(x*x+y*y)]
        tilt = math.degrees(math.acos(max(-1.0, min(1.0, actual_up[2]))))
        reference = motion.get("expected_up") if motion and imu.get("calibration_applied") else None
        unexpected_tilt = math.degrees(math.acos(max(-1.0, min(1.0,
            sum(a*b for a, b in zip(actual_up, reference)))))) if reference is not None else tilt
        # Acceleration/rotation alone cannot identify an outside disturbance
        # while the body is executing a requested movement. Use the firmware's
        # sampled execution phase for poses, clips, manual and generated motion
        # as well as locomotion. Tilt is still checked against expected_up.
        commanded_movement = bool(motion and motion["phase"] in {"entry", "motion", "replanning"})
        turning_commanded = commanded_movement and _is_turning_commanded(
            motion, body_command, body_command_sequence
        )
        release_settle_until_us = state.get("release_settle_until_us")
        release_settling = (
            (release_settle_until_us is not None and at <= release_settle_until_us)
            or bool(
                phase == "off"
                and has_valid_sampled_us
                and 0 <= at - sampled_us <= RELEASE_SETTLE_US
            )
        )
        hold_settle_until_us = state.get("hold_settle_until_us")
        hold_settling = hold_settle_until_us is not None and at <= hold_settle_until_us
        reacting = imu.get("face_token", "").startswith("be_")
        accel = abs(math.hypot(*imu["acceleration_m_s2"])/9.80665 - 1)
        rotation = math.degrees(math.hypot(*imu["angular_rate_rad_s"]))
        raw_heading = math.degrees(math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z)))
        if "yaw_heading" not in state:
            state["yaw_heading"] = raw_heading
            state["yaw_deg"] = raw_heading
        else:
            delta_yaw = (raw_heading - state["yaw_heading"] + 180.0) % 360.0 - 180.0
            state["yaw_heading"] = raw_heading
            state["yaw_deg"] = state["yaw_deg"] + delta_yaw
        if (
            "yaw_anchor_deg" not in state
            or phase != prev_phase
            or (commanded_movement and motion_seq != prev_motion_seq)
            or (commanded_movement and turning_commanded)
            or (not commanded_movement and (release_settling or hold_settling or rotation < STATIONARY_YAW_REANCHOR_DPS))
        ):
            state["yaw_anchor_deg"] = state["yaw_deg"]
        uncommanded_yaw = state["yaw_deg"] - state["yaw_anchor_deg"]
        evidence = {"imu": imu, "tilt_degrees": tilt, "acceleration_change_g": accel,
                    "unexpected_tilt_degrees": unexpected_tilt, "motion": motion,
                    "rotation_dps": rotation, "uncommanded_yaw_degrees": uncommanded_yaw,
                    "thresholds": config}
        candidates = []
        if unexpected_tilt < config["tip_clear_degrees"]:
            state["tipped"] = False
        if unexpected_tilt > config["tip_degrees"]:
            state.setdefault("tip_since", at)
            if (config["tip_enabled"] and not state["tipped"]
                    and at-state["tip_since"] >= config["tip_hold_ms"]*1000):
                state["tipped"] = True
                candidates.append("tipped")
        else:
            state.pop("tip_since", None)
        if accel < config["rapid_clear_accel_g"] and rotation < config["rapid_clear_rotation_dps"]:
            state["rapid"] = False
            state["gross_wrench_active"] = False
        yaw_wrench = (
            not turning_commanded
            and abs(uncommanded_yaw) >= UNCOMMANDED_YAW_WRENCH_DEGREES
            and rotation >= UNCOMMANDED_YAW_MIN_ROTATION_DPS
        )
        gross_shock = (
            not state.get("gross_wrench_active", False)
            and (accel >= GROSS_WRENCH_ACCEL_G or rotation >= GROSS_WRENCH_ROTATION_DPS)
        )
        rapid_crossing = config["rapid_enabled"] and not state["rapid"] and (
            accel > config["rapid_accel_g"] or rotation > config["rapid_rotation_dps"]
        )
        if rapid_crossing:
            state["rapid"] = True
        if config["rapid_enabled"]:
            if not commanded_movement and not release_settling and not hold_settling:
                if rapid_crossing or yaw_wrench:
                    state["rapid"] = True
                    state["yaw_anchor_deg"] = state["yaw_deg"]
                    candidates.append("rapid_movement")
            elif commanded_movement and (yaw_wrench or gross_shock):
                state["rapid"] = True
                state["yaw_anchor_deg"] = state["yaw_deg"]
                if gross_shock:
                    state["gross_wrench_active"] = True
                candidates.append("rapid_movement")
        # A confirmed tip is recovery evidence, not a cosmetic reaction.
        # Its own clear/trigger transition prevents repeats while still tipped;
        # a reaction face or recent notification must not discard a new fall.
        events = []
        now = self.clock()
        for kind in candidates:
            last = self.last_motion_report.get(robot_id)
            if kind == "tipped" or (not reacting and (last is None or now - last >= config["motion_cooldown_s"])):
                self.last_motion_report[robot_id] = now
                events.append(self.event(robot_id, epoch, kind, evidence))
        return events

    def status(self):
        return {"defaults": dict(DEFAULTS), "robots": deepcopy(self.settings),
                "recent": list(self.recent)}
